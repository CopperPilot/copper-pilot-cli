"""Branded Textual application for the hosted CopperPilot agent."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import uuid
from pathlib import Path
from time import monotonic
from typing import Any

import pyperclip
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from textual import on
from textual.actions import SkipAction
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.content import Content
from textual.events import MouseUp
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import Input, Label, OptionList, TextArea
from textual.widgets.option_list import Option

from copper_pilot_cli import copper_theme
from copper_pilot_cli import textual_patches as _textual_patches  # noqa: F401
from copper_pilot_cli._version import __version__
from copper_pilot_cli.agents import (
    PROVIDER_HELP,
    PROVIDER_LABELS,
    AgentSelection,
    Provider,
    selection_from_state,
)
from copper_pilot_cli.agents.catalog import CLAUDE_MODELS, AgentModel, effort_label
from copper_pilot_cli.agents.claude_driver import CLAUDE_INSTALL_HINT, claude_status
from copper_pilot_cli.agents.claude_driver import sdk_available as claude_sdk_available
from copper_pilot_cli.agents.codex_driver import codex_status, list_codex_models
from copper_pilot_cli.agents.runtime import set_plan_status
from copper_pilot_cli.agents.session import PLAN_READY_KIND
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
    meter_level,
    meter_text,
    parse_context_usage,
    stored_usage,
)
from copper_pilot_cli.checkpoint_events import REPLAY_SKIPPED_TYPES
from copper_pilot_cli.clipboard import copy_selection_to_clipboard
from copper_pilot_cli.copper_api import format_token_limits, token_limits, usage_error_message
from copper_pilot_cli.copper_auth import DeviceLogin, clear_credential
from copper_pilot_cli.copper_btw import (
    MAX_IN_FLIGHT,
    LiveTool,
    LiveTurn,
    SideQuestionError,
    SideQuestionLog,
    build_side_request,
    live_snapshot,
    run_side_question,
    snapshot_args,
)
from copper_pilot_cli.copper_chrome import next_effort, next_mode, slash_catalog
from copper_pilot_cli.copper_features import (
    LocalSkill,
    encode_runtime_context,
    looks_like_kicad_snippet,
    parse_plan,
    path_first_attachment,
    resolve_skill_manifest,
    scan_local_skills,
)
from copper_pilot_cli.copper_graph import (
    CAPACITY_WAIT_EVENT,
    PROVIDER_BUSY_PAUSED_MESSAGE,
    RESUME_EVENT,
    RETRY_EVENT,
    CopperGraphRuntime,
)
from copper_pilot_cli.copper_hooks import HookRunner
from copper_pilot_cli.copper_models import (
    ChatModelCatalog,
    cached_chat_model_catalog,
    is_model_fallback_event,
    model_fallback_notice,
    model_selector_enabled,
    normalize_model_id,
    turn_model,
)
from copper_pilot_cli.copper_preferences import (
    acknowledge_auto_notice,
    acknowledge_yolo,
    auto_notice_acknowledged,
    save_agent_selection,
    save_approval_mode,
    save_shell_auto_allow_settings,
    save_theme,
    saved_agent_options,
    saved_theme,
    shell_auto_allow_settings,
    yolo_acknowledged,
)
from copper_pilot_cli.copper_presentation import (
    ChatScroll,
    HelpCard,
    LoadingWidget,
    StatusBar,
    TurnEvent,
    TurnPhase,
    TurnState,
    WelcomeBanner,
)
from copper_pilot_cli.copper_protocol import (
    CopperEffort,
    CopperMode,
    HostedChatClient,
    normalize_effort,
)
from copper_pilot_cli.copper_status_events import (
    SubagentStatus,
    normalize_subagent_status,
)
from copper_pilot_cli.copper_tools import (
    ApprovalMode,
    ApprovalRequest,
    LocalToolBroker,
)
from copper_pilot_cli.copper_update import (
    check_for_background_notice,
    check_for_update,
    mark_notice_shown,
    notice_message,
)
from copper_pilot_cli.copper_widgets import (
    MAX_WIDGET_TEXT,
    ApprovalDecision,
    ApprovalMenu,
    AssistantMessage,
    BtwPanel,
    ChatInput,
    CompletionEntry,
    ErrorMessage,
    ReasoningMessage,
    ResumeNotice,
    ShortcutsPanel,
    ThreadSelectorScreen,
    ToolCallMessage,
    ToolGroupSummary,
    UserMessage,
    WorkRunGroup,
)
from copper_pilot_cli.copper_workspace import (
    discover_workspace,
    recent_workspaces,
    remember_workspace,
)
from copper_pilot_cli.media_utils import get_clipboard_image
from copper_pilot_cli.sessions import generate_thread_id

logger = logging.getLogger(__name__)


class ChoiceScreen(ModalScreen[str | None]):
    """Small reusable command/approval picker."""

    AUTO_FOCUS = "OptionList"
    DEFAULT_CSS = """
    ChoiceScreen {
        align: center middle;
    }
    ChoiceScreen > #choice-box {
        width: 72;
        max-width: 95%;
        height: auto;
        max-height: 80%;
        border: solid $primary;
        background: $surface;
        padding: 1 2;
    }
    ChoiceScreen OptionList {
        height: auto;
        max-height: 16;
    }
    """

    def __init__(self, title: str, options: list[tuple[str, str]]) -> None:
        super().__init__()
        self.title_text = title
        self.options = options

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="choice-box"):
            yield Label(Content(self.title_text))
            yield OptionList(*(Option(Content(label), id=value) for value, label in self.options))

    @on(OptionList.OptionSelected)
    def selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(str(event.option.id))


class QuestionScreen(ModalScreen[str | None]):
    """Free-form hosted ask-user prompt."""

    AUTO_FOCUS = "#answer"
    DEFAULT_CSS = """
    QuestionScreen { align: center middle; }
    QuestionScreen > #question-box {
        width: 72;
        max-width: 95%;
        height: auto;
        border: solid $primary;
        background: $surface;
        padding: 1 2;
    }
    """

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="question-box"):
            yield Label(Content(self.question))
            yield Input(placeholder="Type your answer and press Enter", id="answer")

    @on(Input.Submitted)
    def answer(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)


async def _await_worker_shielded(worker: Any) -> None:
    """Wait for ``worker`` without letting our own cancellation reach it.

    ``Worker.wait()`` awaits the worker's task directly, so if the *caller*
    (not the worker) is cancelled while suspended there, Textual mistakes it
    for the worker itself being cancelled and mutates ``worker.state``
    accordingly, even though the worker is still running. ``asyncio.shield``
    keeps that await on its own task so our cancellation only ends our wait.
    """

    def _consume(fut: asyncio.Future[None]) -> None:
        # ``.exception()`` on a cancelled Future raises CancelledError itself;
        # calling it unguarded here would escape as an unhandled exception in
        # the done-callback (the loop's exception handler, not this coroutine).
        if not fut.cancelled():
            fut.exception()

    waiting = asyncio.ensure_future(worker.wait())
    waiting.add_done_callback(_consume)
    await asyncio.shield(waiting)


class CopperPilotApp(App[None]):
    """Textual client retaining dcode's core chat widgets."""

    TITLE = "CopperPilot"
    SUB_TITLE = "Hosted electronics design agent"
    BINDINGS = [
        ("ctrl+c", "cancel_or_quit", "Cancel"),
        ("ctrl+v", "paste_or_attach", "Paste"),
        ("ctrl+r", "resume_thread", "Resume"),
        Binding("shift+tab", "cycle_mode", "Mode", show=False, priority=True),
        Binding("ctrl+e", "cycle_effort", "Effort", show=False, priority=True),
        ("ctrl+q", "quit", "Quit"),
    ]
    CSS = """
    Screen {
        background: $background;
    }
    #transcript {
        height: 1fr;
        padding: 1 2;
    }
    #copper-status {
        height: 1;
        padding: 0 2;
        color: $text-muted;
        background: $surface;
    }
    """

    def __init__(
        self,
        runtime: CopperGraphRuntime,
        broker: LocalToolBroker,
        workspace: Path,
        thread_id: str,
        *,
        mode: CopperMode = CopperMode.AGENT,
        effort: CopperEffort = CopperEffort.BALANCED,
        model: str | None = None,
        catalog: ChatModelCatalog | None = None,
        initial_message: str | None = None,
        agent_selection: AgentSelection | None = None,
    ) -> None:
        super().__init__()
        # Who runs this chat's agent (``/provider``); new chats: CopperPilot.
        self.agent_selection = agent_selection or AgentSelection()
        # ``--provider`` wins over the provider stored in a resumed thread, once.
        self._provider_override = agent_selection is not None
        # A Plan-mode plan from the user's agent awaiting accept/reject, and
        # the plan an accepted build turn is building.
        self._pending_plan: tuple[str, str] | None = None
        self._building_plan: str | None = None
        self.runtime = runtime
        self.broker = broker
        self.workspace = workspace
        self.thread_id = thread_id
        self.copper_mode = mode
        self.copper_effort = effort
        self.copper_model: str | None = normalize_model_id(model) or None
        self.catalog = catalog or cached_chat_model_catalog()
        self.initial_message = initial_message
        self._turn_task: asyncio.Task[None] | None = None
        self._update_notice_task: asyncio.Task[None] | None = None
        self._cancel_requested = False
        self._assistant: AssistantMessage | None = None
        self._last_assistant_content = ""
        self._reasoning: ReasoningMessage | None = None
        self._tools: dict[str, ToolCallMessage] = {}
        self._subagent_tools: dict[str, ToolCallMessage] = {}
        self._subagent_statuses: dict[str, SubagentStatus] = {}
        self._plan_switch_tool: ToolCallMessage | None = None
        self._tool_groups: dict[str, ToolGroupSummary] = {}
        self._tool_group: ToolGroupSummary | None = None
        self._work_run: WorkRunGroup | None = None
        self._pending_media: list[Any] = []
        self._skills: dict[str, LocalSkill] = {}
        self._builtin_command_names: set[str] = set()
        self._selected_skill: str | None = None
        # "idle" (no local skills, or a cancelled sync with no replacement),
        # "pending" (sync in flight), "ready", or "failed".
        self._skill_manifest_state: str = "idle"
        self._skill_manifest_error: str | None = None
        self._skill_resolve_worker: Any = None
        # Bumped on every _load_skills() call so a stale sync's result (from an
        # old workspace, credential, or a completion that races a cancellation)
        # can tell it no longer owns the state and discard itself.
        self._skill_manifest_generation = 0
        self._turn_error_rendered = False
        # Live "next try in N s" countdown while the provider is out of capacity.
        self._countdown: Any = None
        self._capacity_notified = False
        self._loading: LoadingWidget | None = None
        self._turn_state = TurnState()
        # Chat context protocol v1: the last measured context size and the
        # current compaction record of this thread.
        self._context_usage: dict[str, Any] | None = None
        self._compaction: dict[str, Any] | None = None
        # When /compact last warned about active subagent workers (monotonic).
        self._compact_warned_at: float | None = None
        self._turn_query = ""
        self._turn_tool_start = 0
        self._btw = SideQuestionLog()
        self._btw_tasks: set[asyncio.Task[None]] = set()
        self._btw_task_by_id: dict[int, asyncio.Task[None]] = {}
        self._btw_runner = run_side_question
        self._register_copper_theme()
        self.hooks = HookRunner(workspace, broker)
        self.broker.approve = self.request_approval
        self.broker.ask_user = self.request_question

    def _register_copper_theme(self) -> None:
        copper_theme.set_active_theme(saved_theme())
        for name, tokens in copper_theme.PRESETS.items():
            self.register_theme(
                Theme(
                    name=copper_theme.textual_theme_name(name),
                    primary=tokens["orange-600"].hex,
                    secondary=tokens["orange-500"].hex,
                    accent=tokens["orange-500"].hex,
                    foreground=tokens["text"].hex,
                    background=tokens["bg"].hex,
                    surface=tokens["surface"].hex,
                    panel=tokens["divider"].hex,
                    success=tokens["status-ok"].hex,
                    warning=tokens["status-warn"].hex,
                    error=tokens["status-error"].hex,
                    dark=copper_theme.is_dark(name),
                    variables=copper_theme.css_variables(theme=name),
                )
            )
        self.theme = copper_theme.textual_theme_name()

    def apply_copper_theme(self, name: str) -> None:
        """Switch preset, save it, and repaint widgets that bake colours into content."""
        copper_theme.set_active_theme(name)
        try:
            save_theme(name)
        except OSError:
            self.notify("Theme applied, but it could not be saved.", severity="warning")
        self.theme = copper_theme.textual_theme_name(name)
        self.refresh_chrome()

    def refresh_chrome(self) -> None:
        """Redraw widgets whose colours are computed in Python, not CSS."""
        for widget in (
            *self.query(WelcomeBanner),
            *self.query(StatusBar),
            *self.query(HelpCard),
            *self.query(ShortcutsPanel),
            *self.query(BtwPanel),
        ):
            widget._redraw()
        for composer in self.query(ChatInput):
            composer._redraw_frame()
            composer._paint_options()
        for loading in self.query(LoadingWidget):
            loading.set_status(loading.status_text)

    def get_theme_variable_defaults(self) -> dict[str, str]:
        return copper_theme.css_variable_defaults()

    def compose(self) -> ComposeResult:
        with ChatScroll(id="transcript"):
            yield WelcomeBanner(self.workspace, model=self.copper_effort.value)
        yield BtwPanel()
        yield ChatInput(cwd=self.workspace)
        yield StatusBar(
            self.workspace,
            self.broker.mode.value,
            mode=self.copper_mode.value,
            effort=self.copper_effort.value,
        )

    async def on_mount(self) -> None:
        await self._hydrate()
        self._load_skills()
        if self.broker.mode is ApprovalMode.YOLO and not yolo_acknowledged():
            self.broker.mode = ApprovalMode.MANUAL
            self.call_after_refresh(self._activate_approval, ApprovalMode.YOLO)
        self._update_status()
        self.query_one(ChatInput).focus()
        if self.initial_message:
            self.call_after_refresh(self._submit, self.initial_message)
        self._update_notice_task = asyncio.create_task(self._show_update_notice())

    async def _show_update_notice(self) -> None:
        try:
            update = await check_for_background_notice()
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        if update is None or not self.is_running:
            return
        # Release text is untrusted; Textual markup is disabled so it stays literal.
        self.notify(notice_message(update), timeout=10, markup=False)
        mark_notice_shown(update)

    def on_mouse_up(self, event: MouseUp) -> None:  # noqa: ARG002
        """Copy selection after Textual completes its click-chain update."""
        self.call_after_refresh(
            copy_selection_to_clipboard,
            self,
            screen=self.screen,
        )

    async def on_unmount(self) -> None:
        self._cancel_btw_tasks()
        if self._update_notice_task is not None:
            self._update_notice_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._update_notice_task
        try:
            if self._turn_task and not self._turn_task.done():
                with contextlib.suppress(Exception):
                    await self.runtime.acancel()
                self._turn_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._turn_task
        finally:
            await self.broker.cancel_all()

    def _config(self) -> dict[str, Any]:
        return self.runtime.config(self.thread_id, self.workspace)

    async def _hydrate(self) -> None:
        state = await self.runtime.aget_state(self._config())
        values = getattr(state, "values", {}) or {}
        self._tools.clear()
        self._subagent_tools.clear()
        self._subagent_statuses.clear()
        self._plan_switch_tool = None
        self._tool_groups.clear()
        self._tool_group = None
        self._work_run = None
        self._assistant = None
        self._reasoning = None
        messages = values.get("messages", [])
        for message in messages if isinstance(messages, list) else []:
            if isinstance(message, HumanMessage):
                self._finalize_work_run()
                await self._mount(UserMessage(str(message.content)))
            elif isinstance(message, ToolMessage):
                tool = self._tools.get(str(message.tool_call_id))
                if tool:
                    if message.additional_kwargs.get("copper_rejected") is True:
                        tool.set_rejected(str(message.content))
                        if tool.group is not None and tool.group.work_run is not None:
                            tool.group.work_run.mark_failed()
                    elif getattr(message, "status", None) == "error" or (
                        isinstance(message.artifact, dict)
                        and isinstance(message.artifact.get("exit_code"), int)
                        and message.artifact["exit_code"] != 0
                    ):
                        tool.set_error(str(message.content))
                        if tool.group is not None and tool.group.work_run is not None:
                            tool.group.work_run.mark_failed()
                    else:
                        tool.set_success(str(message.content))
            elif isinstance(message, AIMessage):
                if message.content:
                    self._finalize_work_run()
                    self._last_assistant_content = str(message.content)[:MAX_WIDGET_TEXT]
                    await self._mount(AssistantMessage(str(message.content)))
                for call in message.tool_calls:
                    arguments = call.get("args")
                    tool = ToolCallMessage(
                        str(call.get("name") or "tool"),
                        arguments if isinstance(arguments, dict) else {},
                        workspace=self.workspace,
                    )
                    tool_id = str(call.get("id") or "")
                    self._tools[tool_id] = tool
                    group = await self._ensure_tool_group(timed=False)
                    self._tool_groups[tool_id] = group
                    await group.add_tool(tool)
                    tool.set_running()
        self._finalize_work_run()
        try:
            self.copper_mode = CopperMode(values.get("copper_mode", self.copper_mode.value))
        except ValueError:
            self.copper_mode = CopperMode.AGENT
        self.copper_effort = normalize_effort(values.get("copper_effort", CopperEffort.BALANCED))
        self.copper_model = normalize_model_id(values.get("copper_model")) or None
        if self._provider_override:
            self._provider_override = False
        else:
            self.agent_selection = selection_from_state(
                values.get("copper_provider"), values.get("copper_agent")
            )
        self.runtime.agent.mode = self.copper_mode
        self.runtime.agent.effort = self.copper_effort
        self.runtime.agent.model = self.copper_model
        events = values.get("copper_events", [])
        for event in events if isinstance(events, list) else []:
            if not isinstance(event, dict):
                continue
            # Text and tool frames are in ``messages``; the stored log may omit them.
            if str(event.get("type")) not in REPLAY_SKIPPED_TYPES:
                await self._custom_event(event)
        self._context_usage = stored_usage(values)
        self._compaction = current_compaction(values)
        self._update_status()
        await self._show_unfinished_turn()
        if messages or events:
            self.query_one("#transcript", ChatScroll).scroll_end(animate=False)

    async def _unfinished_turn(self) -> Any:
        probe = getattr(self.runtime, "unfinished_turn", None)
        if probe is None:
            return None
        try:
            return await probe(self._config())
        except Exception as exc:  # noqa: BLE001 - a broken journal must not block the app
            logger.warning("Could not read the unfinished turn (%s)", type(exc).__name__)
            return None

    async def _show_unfinished_turn(self) -> None:
        """Offer to resume a turn that a crash, quit or dropped connection cut short."""
        journal = await self._unfinished_turn()
        if journal is None:
            return
        query = " ".join(str(journal.query).split())
        query = query if len(query) <= 80 else query[:79] + "…"
        error = journal.last_error or {}
        detail = f" Last error: {error.get('type')}." if error.get("type") else ""
        tools = len(journal.tool_events)
        done = f" {tools} tool call{'s' if tools != 1 else ''} recorded." if tools else ""
        await self._mount(
            ResumeNotice(
                f"Unfinished turn: “{query}”.{done}{detail} "
                "Type /resume (or “continue”) to pick it up where it left off."
            )
        )

    def _load_skills(self) -> None:
        skills, diagnostics = scan_local_skills(self.workspace)
        self._skills = {skill.id: skill for skill in skills}
        catalog = slash_catalog(include_model=model_selector_enabled())
        command_names = {name.removeprefix("/") for name, _description in catalog}
        # Built-in commands always win: a skill named e.g. "skills" would
        # otherwise shadow /skills and make /skills retry unreachable.
        self._builtin_command_names = command_names
        entries = [
            CompletionEntry(name=name, description=description, display_name=name)
            for name, description in catalog
        ]
        entries.extend(skill.command_entry() for skill in skills if skill.id not in command_names)
        self.query_one(ChatInput).update_slash_commands(entries)
        for message in diagnostics[:3]:
            self.notify(message, severity="warning", markup=False)
        self._skill_manifest_error = None
        self._skill_manifest_generation += 1
        generation = self._skill_manifest_generation
        # A new sync must never run under a workspace's or credential's old
        # manifest id, and a failed or superseded sync must not leave one
        # dangling either.
        self.runtime.agent.skill_manifest_id = None
        if skills:
            self._skill_manifest_state = "pending"
            self._skill_resolve_worker = self.run_worker(
                self._resolve_skills(skills, generation), exclusive=True, group="skills"
            )
        else:
            # No new worker starts in this group, so nothing auto-cancels a
            # still-running previous sync (e.g. a workspace with no skills,
            # or a logout); cancel it ourselves instead of leaving it to
            # finish against a stale generation.
            if self._skill_resolve_worker is not None:
                self._skill_resolve_worker.cancel()
            self._skill_manifest_state = "idle"
            self._skill_resolve_worker = None

    async def _resolve_skills(self, skills: list[LocalSkill], generation: int) -> None:
        credential = self.runtime.agent.credential
        if credential is None:
            if generation == self._skill_manifest_generation:
                self._skill_manifest_state = "failed"
                self._skill_manifest_error = "Not authenticated."
                self._notify_skill_sync_failed()
            return
        try:
            response = await resolve_skill_manifest(credential, skills)
        except asyncio.CancelledError:
            # Leave state alone if a replacement sync (newer generation)
            # already owns it; otherwise this cancellation has no successor,
            # so recover to idle instead of leaving "pending" forever.
            if generation == self._skill_manifest_generation:
                self._skill_manifest_state = "idle"
                self._skill_manifest_error = None
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the user, not swallowed
            if generation == self._skill_manifest_generation:
                self._skill_manifest_state = "failed"
                self._skill_manifest_error = str(exc) or type(exc).__name__
                self._notify_skill_sync_failed()
            return
        if generation != self._skill_manifest_generation:
            # Superseded by a newer sync (workspace switch, retry, re-login)
            # while this request was in flight; its result is stale.
            return
        manifest_id = response.get("effective_manifest_id")
        if not manifest_id:
            self._skill_manifest_state = "failed"
            self._skill_manifest_error = "missing manifest id in response"
            self._notify_skill_sync_failed()
            return
        self.runtime.agent.skill_manifest_id = manifest_id
        self._skill_manifest_state = "ready"

    def _notify_skill_sync_failed(self) -> None:
        self.notify(
            "Local skills could not be synced with CopperPilot "
            f"({self._skill_manifest_error}). Skills can't be used until this "
            "succeeds. Type /skills retry to try again.",
            severity="error",
            markup=False,
        )

    async def _ensure_skill_manifest_ready(self, *, notify_waiting: bool = False) -> bool:
        """Gate a skill invocation on manifest sync, without blocking plain chat."""
        if (
            notify_waiting
            and self._skill_resolve_worker is not None
            and self._skill_manifest_state == "pending"
        ):
            self.notify(
                "Syncing local skills before running this one. Submitting another "
                "message will cancel this request.",
                severity="information",
                markup=False,
            )
        while True:
            worker = self._skill_resolve_worker
            if worker is None or self._skill_manifest_state != "pending":
                break
            with contextlib.suppress(Exception):
                await _await_worker_shielded(worker)
            if self._skill_resolve_worker is worker:
                break
            # A replacement sync started while we waited; follow it instead
            # of reporting the stale worker's outcome.
        if self._skill_manifest_state == "ready":
            return True
        if self._skill_manifest_state == "failed":
            self.notify(
                "This skill is unavailable: the manifest failed to sync "
                f"({self._skill_manifest_error}). Type /skills retry to try again.",
                severity="error",
                markup=False,
            )
            return False
        self.notify(
            "Local skills are still syncing. Try again in a moment.",
            severity="warning",
            markup=False,
        )
        return False

    async def _mount(self, widget: Any) -> None:
        transcript = self.query_one("#transcript", ChatScroll)
        if self._loading is not None and widget is not self._loading and self._loading.is_mounted:
            await transcript.mount(widget, before=self._loading)
        else:
            await transcript.mount(widget)

    async def _ensure_tool_group(self, *, timed: bool = True) -> ToolGroupSummary:
        work_run = await self._ensure_work_run(timed=timed)
        if self._tool_group is None:
            self._tool_group = ToolGroupSummary()
            self._tool_group.work_run = work_run
            await work_run.add_unit(self._tool_group)
        else:
            work_run.touch_unit(self._tool_group)
        return self._tool_group

    async def _ensure_work_run(self, *, timed: bool = True) -> WorkRunGroup:
        if self._work_run is None:
            self._work_run = WorkRunGroup(timed=timed)
            await self._mount(self._work_run)
        return self._work_run

    def _finalize_tool_group(self) -> None:
        if self._tool_group is not None:
            self._tool_group.finalize()
            self._tool_group = None

    def _finalize_work_run(self) -> None:
        self._finalize_tool_group()
        if self._work_run is not None:
            self._work_run.finalize()
            self._work_run = None

    async def _reset_transcript(self) -> None:
        transcript = self.query_one("#transcript", ChatScroll)
        await transcript.remove_children()
        await transcript.mount(WelcomeBanner(self.workspace, model=self.copper_effort.value))
        self._clear_btw()
        self._turn_query = ""
        self._turn_tool_start = 0
        for panel in self.query(BtwPanel):
            panel.close()
        self._assistant = None
        self._reasoning = None
        self._tools.clear()
        self._subagent_tools.clear()
        self._subagent_statuses.clear()
        self._plan_switch_tool = None
        self._tool_groups.clear()
        self._tool_group = None
        self._work_run = None

    async def _wait_for_modal(self, screen: ModalScreen[Any]) -> Any:
        """Await a modal without requiring the caller to be a Textual worker."""
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

        def dismissed(result: Any) -> None:
            if not future.done():
                future.set_result(result)

        self.push_screen(screen, dismissed)
        try:
            return await future
        except asyncio.CancelledError:
            if self.screen is screen:
                screen.dismiss(None)
            raise

    def _update_status(self, detail: str = "") -> None:
        bar = self.query_one(StatusBar)
        bar.set_approval_mode(self.broker.mode.value)
        bar.set_session(
            mode=self.copper_mode.value,
            effort=self.copper_effort.value,
            agent=self.agent_selection.label() if self.agent_selection.is_byo else None,
        )
        usage = self._context_usage or {}
        tokens = usage.get("context_tokens")
        limit = usage.get("context_limit") or self.catalog.context_window(
            self.copper_effort, self.copper_model
        )
        if isinstance(tokens, int) and isinstance(limit, int) and limit > 0:
            bar.set_context(
                meter_text(tokens, limit),
                meter_level(tokens, limit, self.catalog.context_policy),
            )
        else:
            bar.set_context(None)
        self.query_one(ChatInput).set_chrome(self.copper_mode.value, self.broker.mode.value)
        banner = self.query(WelcomeBanner)
        if banner:
            banner.first().set_model(self.copper_effort.value)
        if detail and self._loading is not None:
            self._loading.set_status(detail)

    def _effective_model(self) -> str:
        """Model id the next turn will run on (Balanced is pinned server-side)."""
        return self.catalog.effective_model(self.copper_effort, self.copper_model)

    async def _choose_model(self, argument: str = "") -> None:
        """``/model [id]``: pick an Intelligence model; choosing one selects Intelligence."""
        if argument:
            model = self.catalog.get(argument)
            if model is None:
                await self._mount(
                    ErrorMessage(
                        f"Unknown model {argument!r}. "
                        f"Known ids: {', '.join(self.catalog.picker_ids)}."
                    )
                )
                return
            choice: str | None = model.id
        else:
            current = self.catalog.selection(self.copper_model)
            choice = await self._wait_for_modal(
                ChoiceScreen(
                    "CopperPilot model (Intelligence)",
                    [
                        (
                            item.id,
                            f"{item.label}{' (current)' if item.id == current else ''}",
                        )
                        for item in self.catalog.picker_models
                    ],
                )
            )
        if not choice:
            return
        self.copper_model = choice
        self.runtime.agent.model = choice
        if self.copper_effort is not CopperEffort.INTELLIGENCE:
            self.copper_effort = CopperEffort.INTELLIGENCE
            self.runtime.agent.effort = CopperEffort.INTELLIGENCE
            self.notify(
                f"Effort set to Intelligence for {self.catalog.label(choice)} (paid plan).",
                markup=False,
            )
        self._update_status()

    async def _choose_provider(self, argument: str = "") -> None:
        """``/provider [copperpilot|claude|codex]``: who runs this chat's agent.

        Claude Agent and Codex are the user's own installed agents with their
        own login; CopperPilot never handles their credentials or bills their
        tokens. Switching mid-chat hands the chat over with a capped summary.
        """
        if self._turn_task and not self._turn_task.done():
            self.notify("Wait for the turn to finish before switching.", markup=False)
            return
        if argument and argument not in {item.value for item in Provider}:
            await self._mount(ErrorMessage("Usage: /provider [copperpilot|claude|codex]"))
            return
        self._update_status("Checking your agents")
        claude, codex = await asyncio.gather(claude_status(), codex_status())
        self._update_status()
        choice = argument or await self._wait_for_modal(
            ChoiceScreen(
                f"Who runs the agent? (now: {self.agent_selection.label()})",
                [
                    (Provider.COPPERPILOT.value, "CopperPilot — hosted, Balanced or Intelligence"),
                    (Provider.CLAUDE.value, f"Claude Agent — {claude.label}"),
                    (Provider.CODEX.value, f"Codex — {codex.label}"),
                ],
            )
        )
        if not choice:
            return
        provider = Provider(choice)
        if provider is Provider.COPPERPILOT:
            effort = await self._wait_for_modal(
                ChoiceScreen(
                    "CopperPilot effort",
                    [(item.value, item.value.title()) for item in CopperEffort],
                )
            )
            if not effort:
                return
            self.copper_effort = CopperEffort(effort)
            self.runtime.agent.effort = self.copper_effort
            self.agent_selection = AgentSelection()
            self._update_status()
            self.notify(f"CopperPilot · {self.copper_effort.value.title()}", markup=False)
            return
        status = claude if provider is Provider.CLAUDE else codex
        if provider is Provider.CLAUDE and not claude_sdk_available():
            await self._mount(ErrorMessage(CLAUDE_INSTALL_HINT))
            return
        if not status.installed:
            await self._mount(ErrorMessage(f"{PROVIDER_LABELS[provider]} is {status.label}."))
            return
        if status.logged_in is False:
            await self._mount(
                ErrorMessage(f"{PROVIDER_LABELS[provider]} is {status.label}, then /provider.")
            )
            return
        selection = await self._choose_agent_options(provider)
        if selection is None:
            return
        self.agent_selection = selection
        save_agent_selection(provider.value, selection.options())
        self._update_status()
        await self._mount(
            AssistantMessage(
                f"*This chat now runs on {selection.label()} ({PROVIDER_HELP[provider]}). "
                "CopperPilot adds its design tools (edits included); "
                "`copperpilot_subagent` is optional. "
                "Your agent's tokens are your own and are never billed by CopperPilot; "
                "CopperPilot tool use is billed as usual.*"
            )
        )

    async def _choose_agent_options(self, provider: Provider) -> AgentSelection | None:
        stored = saved_agent_options(provider.value)
        if provider is Provider.CLAUDE:
            models = list(CLAUDE_MODELS)
        else:
            self._update_status("Asking Codex for its models")
            models = await list_codex_models()
            self._update_status()
        model: AgentModel | None = None
        if models:
            current = stored.get("model")
            picked = await self._wait_for_modal(
                ChoiceScreen(
                    f"{PROVIDER_LABELS[provider]} model",
                    [
                        (
                            item.id,
                            f"{item.label}"
                            + (" (legacy)" if item.legacy else "")
                            + (" (default)" if item.is_default else "")
                            + (" (last used)" if item.id == current else ""),
                        )
                        for item in sorted(models, key=lambda entry: entry.legacy)
                    ],
                )
            )
            if not picked:
                return None
            model = next((item for item in models if item.id == picked), None)
        effort: str | None = None
        if model is not None and model.efforts:
            effort = await self._wait_for_modal(
                ChoiceScreen(
                    "Reasoning effort",
                    [
                        (
                            value,
                            effort_label(value)
                            + (" (default)" if value == model.default_effort else ""),
                        )
                        for value in model.efforts
                    ],
                )
            )
            if not effort:
                return None
        fast = False
        if model is not None and model.fast_mode:
            fast = (
                await self._wait_for_modal(
                    ChoiceScreen("Fast mode", [("off", "Off (default)"), ("on", "On")])
                )
                == "on"
            )
        return AgentSelection(
            provider=provider,
            model=model.id if model is not None else None,
            effort=effort,
            fast_mode=fast,
        )

    async def _start_loading(self) -> None:
        await self._stop_loading()
        self._loading = LoadingWidget()
        self.query_one(ChatInput).set_busy(True)
        await self._mount(self._loading)

    @on(ChatInput.ToggleShortcuts)
    def toggle_shortcuts(self) -> None:
        existing = self.query("#shortcuts-panel")
        if existing:
            existing.first().remove()
            return
        self.mount(ShortcutsPanel(), before=self.query_one(ChatInput))

    @on(ChatInput.DismissShortcuts)
    def dismiss_shortcuts(self) -> None:
        existing = self.query("#shortcuts-panel")
        if existing:
            existing.first().remove()

    @on(ChatInput.StopTurn)
    async def stop_turn(self) -> None:
        if self._turn_task and not self._turn_task.done():
            await self.action_cancel_or_quit()

    async def _stop_loading(self) -> None:
        if self._loading is None:
            return
        loading, self._loading = self._loading, None
        composer = self.query(ChatInput)
        if composer:
            composer.first().set_busy(False)
        loading.stop()
        if loading.is_mounted:
            await loading.remove()

    async def _close_streams(self) -> None:
        if self._assistant is not None:
            await self._assistant.stop_stream()
        if self._reasoning is not None:
            await self._reasoning.stop_stream()

    def _settle_active_tools(self, message: str) -> None:
        for tool in self._tools.values():
            if tool.status in {"pending", "running", "approval"}:
                tool.set_error(message)

    async def _finalize_turn(self, phase: TurnPhase, message: str | None = None) -> None:
        await self._close_streams()
        await self._stop_loading()
        if phase is TurnPhase.CANCELLED:
            self._settle_active_tools(message or "Cancelled by user")
        elif phase is TurnPhase.FAILED:
            self._settle_active_tools(message or "Turn failed before the tool completed")
        if phase in {TurnPhase.CANCELLED, TurnPhase.FAILED} and self._work_run is not None:
            self._work_run.mark_failed()
        self._finalize_work_run()
        self._turn_state.phase = phase
        self._update_status()

    @on(ChatInput.Submitted)
    def submitted(self, event: ChatInput.Submitted) -> None:
        self.run_worker(
            self._handle_submission(event.value),
            group="chat-submission",
            exclusive=True,
        )

    async def _handle_submission(self, submitted_value: str) -> None:
        value = submitted_value.strip()
        if not value:
            return
        composer = self.query(ChatInput)
        if composer:
            composer.first().hide_tip()
        token, _, remainder = value.partition(" ")
        bare = token.removeprefix("/").lower()
        # Built-in commands always take precedence over a same-named local
        # skill, so e.g. a skill called "skills" can never hide /skills.
        is_builtin = value.startswith("/") and bare in self._builtin_command_names
        skill = None if is_builtin else self._skills.get(bare)
        if value == "/btw" or value.startswith("/btw "):
            await self._command(value)
        elif skill is not None:
            if self.agent_selection.provider is Provider.COPPERPILOT:
                try:
                    ready = await self._ensure_skill_manifest_ready(notify_waiting=True)
                except asyncio.CancelledError:
                    self.notify(
                        f"/{skill.id} was cancelled because another message was submitted.",
                        severity="warning",
                        markup=False,
                    )
                    raise
                if not ready:
                    return
            self._selected_skill = skill.id
            self.runtime.agent.workflow = skill.id
            await self._submit(remainder.strip() or f"Apply the {skill.label} skill.")
        elif value.startswith("/"):
            await self._command(value)
        else:
            await self._submit(self._prepare_attachments(value))

    def _prepare_attachments(self, value: str) -> str:
        attachments: list[dict[str, Any]] = []
        media = list(self._pending_media)
        if media:
            root = self.workspace / ".copperpilot" / "attachments"
            root.mkdir(parents=True, exist_ok=True)
            for item in media:
                suffix = str(item.format).lower().replace("jpeg", "jpg")
                file = root / f"{uuid.uuid4()}.{suffix}"
                file.write_bytes(base64.b64decode(item.base64_data))
                attachments.append(path_first_attachment(file, self.workspace))
            for item in media:
                value = value.replace(item.placeholder, "", 1).strip()
            self._pending_media.clear()
        snippet = value if looks_like_kicad_snippet(value) else None
        self.runtime.agent.runtime_context = encode_runtime_context(
            attachments=attachments,
            snippet=snippet,
        )
        return "Analyze the pasted KiCad snippet." if snippet else value

    async def _submit(self, value: str) -> None:
        if self._turn_task and not self._turn_task.done():
            self.notify("A turn is already running.", severity="warning", markup=False)
            return
        banner = self.query(WelcomeBanner)
        if banner:
            banner.first().hide_quick_start()
        composer = self.query(ChatInput)
        if composer:
            composer.first().hide_tip()
        for notice in list(self.query(ResumeNotice)):
            await notice.remove()
        self._finalize_work_run()
        self.query_one("#transcript", ChatScroll).anchor()
        await self._mount(UserMessage(value))
        self._turn_query = value
        self._turn_tool_start = len(self._tools)
        self._assistant = None
        self._last_assistant_content = ""
        self._reasoning = None
        self._turn_error_rendered = False
        self._turn_task = asyncio.create_task(self._run_turn(value))

    async def _resume_turn(self) -> None:
        """Continue the thread's unfinished turn from its journal (``/resume``)."""
        if self._turn_task and not self._turn_task.done():
            self.notify("A turn is already running.", severity="warning", markup=False)
            return
        for notice in list(self.query(ResumeNotice)):
            await notice.remove()
        self._finalize_work_run()
        self.query_one("#transcript", ChatScroll).anchor()
        self._turn_tool_start = len(self._tools)
        self._assistant = None
        self._last_assistant_content = ""
        self._reasoning = None
        self._turn_error_rendered = False
        self._turn_task = asyncio.create_task(self._run_turn(None))

    async def _run_turn(self, value: str | None) -> None:
        """Run one turn; ``value=None`` resumes the unfinished turn instead."""
        try:
            self._cancel_requested = False
            self._turn_state = TurnState()
            self._turn_state.apply(TurnEvent("turn_started"))
            await self._start_loading()
            self._update_status("Thinking")
            await self.hooks.run("before_turn")
            values: dict[str, Any] = (
                {"copper_resume": {}}
                if value is None
                else {
                    "messages": [HumanMessage(content=value)],
                    "copper_mode": self.copper_mode.value,
                    "copper_effort": self.copper_effort.value,
                    "copper_model": self.copper_model or "",
                    "copper_provider": self.agent_selection.provider.value,
                    "copper_agent": self.agent_selection.options(),
                }
            )
            async for item in self.runtime.astream(values, self._config()):
                namespace, mode, data = item
                del namespace
                if mode == "custom" and isinstance(data, dict):
                    await self._custom_event(data)
            await self.hooks.run("after_turn")
            if self._cancel_requested:
                self.notify("Turn cancelled.", severity="warning", markup=False)
                await self._finalize_turn(TurnPhase.CANCELLED)
            elif self._turn_error_rendered:
                await self._finalize_turn(TurnPhase.FAILED)
            else:
                await self._finalize_turn(TurnPhase.COMPLETED)
                if self._building_plan is not None:
                    set_plan_status(self.workspace, self._building_plan, "done")
                    self.notify("Plan built.", markup=False)
        except asyncio.CancelledError:
            self.notify("Turn cancelled.", severity="warning", markup=False)
            await self._finalize_turn(TurnPhase.CANCELLED)
        except Exception as exc:
            if not self._turn_error_rendered:
                await self._mount(ErrorMessage(str(exc)))
            await self._finalize_turn(TurnPhase.FAILED, str(exc))
        finally:
            self._stop_countdown()
            self._capacity_notified = False
            self.runtime.agent.workflow = None
            self.runtime.agent.plan_context = None
            self.runtime.agent.runtime_context = None
            self._selected_skill = None
            self._turn_task = None
            self._building_plan = None
            if self._pending_plan is not None:
                self.run_worker(self._offer_plan(), group="agent-plan", exclusive=True)

    async def _offer_plan(self) -> None:
        """Accept or reject the plan the user's agent wrote in Plan mode.

        Accept starts an Agent-mode turn on the same agent carrying the plan
        (the ``/build`` path); the plan file goes open → running → done.
        """
        pending, self._pending_plan = self._pending_plan, None
        if pending is None:
            return
        relative, name = pending
        choice = await self._wait_for_modal(
            ChoiceScreen(
                f"Plan ready: {name} ({relative})",
                [("accept", "Accept and build it (Agent mode)"), ("reject", "Reject")],
            )
        )
        if choice != "accept":
            await self._mount(AssistantMessage(f"*Plan rejected: `{relative}`.*"))
            return
        try:
            plan = parse_plan(self.workspace / relative, self.workspace)
        except (OSError, ValueError) as exc:
            await self._mount(ErrorMessage(str(exc)))
            return
        set_plan_status(self.workspace, relative, "running")
        self.runtime.agent.plan_context = plan
        self.runtime.agent.mode = CopperMode.AGENT
        self.copper_mode = CopperMode.AGENT
        self._update_status()
        await self._submit(f"Build the attached plan: {plan.name}")
        self._building_plan = relative

    async def _custom_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        data = event.get("data")
        state_kind = kind.removeprefix("copper.")
        state_data = data
        if state_kind == "tool_request":
            state_kind = "tool_requested"
        elif state_kind == "tool_result" and isinstance(data, dict):
            result = data.get("result")
            rejected = isinstance(result, dict) and result.get("rejected") is True
            failed = isinstance(result, dict) and (
                bool(result.get("error"))
                or (isinstance(result.get("exit_code"), int) and result["exit_code"] != 0)
            )
            state_kind = "tool_phase"
            state_data = {
                "tool_call_id": data.get("tool_call_id"),
                "phase": "rejected" if rejected else "error" if failed else "success",
            }
        elif state_kind == "final":
            failed = isinstance(data, dict) and (
                data.get("success") is False or bool(data.get("error"))
            )
            state_kind = "turn_failed" if failed else "turn_completed"
        elif state_kind == "error":
            state_kind = "turn_failed"
        if not self._turn_state.apply(
            TurnEvent(
                state_kind,
                state_data,
                title=str(event.get("title")) if event.get("title") else None,
                turn_id=str(event.get("turn_id")) if event.get("turn_id") else None,
                sequence=event.get("sequence") if isinstance(event.get("sequence"), int) else None,
                resume_attempt=(
                    event.get("resume_attempt")
                    if isinstance(event.get("resume_attempt"), int)
                    else None
                ),
            )
        ):
            return
        if kind not in {CAPACITY_WAIT_EVENT, RESUME_EVENT}:
            # Any normal frame means the high-demand wait is over.
            self._stop_countdown()
        if kind == "copper.text":
            self._finalize_work_run()
            if self._reasoning is not None:
                await self._reasoning.stop_stream()
                self._reasoning = None
            self._last_assistant_content = (self._last_assistant_content + str(data))[
                :MAX_WIDGET_TEXT
            ]
            if self._assistant is None:
                self._assistant = AssistantMessage()
                await self._mount(self._assistant)
            await self._assistant.append_content(str(data))
        elif kind == "copper.reasoning":
            if self._reasoning is None:
                self._reasoning = ReasoningMessage()
                work_run = await self._ensure_work_run()
                await work_run.add_unit(self._reasoning)
            await self._reasoning.append_content(str(data))
        elif kind == "copper.tool_request" and isinstance(data, dict):
            await self._close_streams()
            self._assistant = None
            self._reasoning = None
            arguments = data.get("arguments")
            tool = ToolCallMessage(
                str(data.get("tool_name") or "tool"),
                arguments if isinstance(arguments, dict) else {},
                workspace=self.workspace,
            )
            tool_id = str(data.get("tool_call_id"))
            self._tools[tool_id] = tool
            group = await self._ensure_tool_group()
            self._tool_groups[tool_id] = group
            await group.add_tool(tool)
            tool.set_running()
        elif kind == "copper.tool_result" and isinstance(data, dict):
            tool = self._tools.get(str(data.get("tool_call_id")))
            if tool:
                result = data.get("result")
                if isinstance(result, dict) and result.get("rejected") is True:
                    tool.set_rejected(str(result.get("error") or "Rejected by user"))
                    if tool.group is not None and tool.group.work_run is not None:
                        tool.group.work_run.mark_failed()
                elif isinstance(result, dict) and (
                    result.get("error")
                    or (isinstance(result.get("exit_code"), int) and result["exit_code"] != 0)
                ):
                    tool.set_error(str(result.get("error") or result.get("result") or result))
                    if tool.group is not None and tool.group.work_run is not None:
                        tool.group.work_run.mark_failed()
                else:
                    tool.set_success(result)
            self._assistant = None
            self._reasoning = None
        elif kind == "copper.status":
            self._update_status(str(data)[:120].replace("\n", " "))
        elif kind == CAPACITY_WAIT_EVENT and isinstance(data, dict):
            self._show_capacity_wait(data, str(event.get("title") or "High demand"))
        elif (
            kind == RESUME_EVENT
            and isinstance(data, dict)
            and data.get("reason") == "provider_busy"
        ):
            delay = data.get("delay_s")
            if data.get("will_retry") and isinstance(delay, (int, float)) and delay >= 1:
                self._start_countdown(
                    "CopperPilot is under high demand; continuing in {seconds} s",
                    delay,
                    "CopperPilot is under high demand; continuing",
                )
            elif data.get("manual_resume") and self._turn_task is not None:
                await self._mount(
                    ResumeNotice(
                        f"{PROVIDER_BUSY_PAUSED_MESSAGE} "
                        "Type /resume (or “continue”) when you are ready."
                    )
                )
        elif kind == RESUME_EVENT and isinstance(data, dict):
            label = str(event.get("title") or "Resuming the turn")
            if data.get("will_retry"):
                self._update_status(label[:120].replace("\n", " "))
            elif data.get("manual_resume") and self._turn_task is not None:
                await self._mount(
                    ResumeNotice(
                        "The turn did not finish; its progress is saved. "
                        "Type /resume (or “continue”) to pick it up where it left off."
                    )
                )
        elif kind == RETRY_EVENT:
            label = str(event.get("title") or "Retrying the hosted turn")
            self._update_status(label[:120].replace("\n", " "))
            if isinstance(data, dict) and data.get("stage") == "scheduled":
                self.notify(label, severity="warning", markup=False)
        elif kind == "copper.status_event" and isinstance(data, dict):
            await self._handle_status_event(data)
        elif kind == COMPACTION_EVENT and isinstance(data, dict):
            await self._compaction_progress(data, str(event.get("title") or ""))
        elif kind == "copper.final" and isinstance(data, dict):
            self._note_context_usage(data.get("context_usage"))
            if (data.get("success") is False or data.get("error")) and self._work_run is not None:
                self._work_run.mark_failed()
            self._finalize_work_run()
            await self._close_streams()
            await self._stop_loading()
            if data.get("success") is False or data.get("error"):
                await self._mount(ErrorMessage(str(data.get("error") or "Hosted chat failed.")))
        elif kind == "copper.error":
            self._turn_error_rendered = True
            message = usage_error_message(data)
            self._settle_active_tools(message)
            if self._work_run is not None:
                self._work_run.mark_failed()
            self._finalize_work_run()
            if not (isinstance(data, dict) and data.get("type") == "provider_busy"):
                # A provider-busy pause already shows its high-demand notice.
                await self._mount(ErrorMessage(message))

    def _show_capacity_wait(self, data: dict[str, Any], title: str) -> None:
        """The hosted model waits for provider capacity: a status, not an error."""
        retry_in = data.get("retry_in_s")
        if data.get("phase") not in {"queued", "retrying"}:
            self._stop_countdown()
            self._update_status("Continuing")
            return
        if not self._capacity_notified:
            self._capacity_notified = True
            self.notify(
                str(data.get("message") or title), title="High demand", markup=False, timeout=8
            )
        if isinstance(retry_in, (int, float)) and retry_in >= 1:
            self._start_countdown(
                "High demand — waiting to continue (next try in {seconds} s)",
                retry_in,
                "High demand — waiting to continue",
            )
        else:
            self._stop_countdown()
            self._update_status(title)

    def _start_countdown(self, template: str, seconds: float, done: str) -> None:
        """Show ``template`` on the working line, counting ``{seconds}`` down to ``done``."""
        self._stop_countdown()
        deadline = monotonic() + seconds

        def tick() -> None:
            remaining = deadline - monotonic()
            if remaining < 0.5:
                self._stop_countdown()
                self._update_status(done)
                return
            self._update_status(template.format(seconds=math.ceil(remaining)))

        self._countdown = self.set_interval(1.0, tick)
        tick()

    def _stop_countdown(self) -> None:
        if self._countdown is not None:
            self._countdown.stop()
            self._countdown = None

    def _note_context_usage(self, value: Any) -> None:
        usage = parse_context_usage(value)
        if usage is not None:
            self._context_usage = {**(self._context_usage or {}), **usage}
            self._update_status()

    async def _compaction_progress(self, data: dict[str, Any], title: str) -> None:
        """Auto-compaction before a turn: a status while it runs, then a printed notice."""
        stage = data.get("stage")
        if stage == "started":
            self._update_status("Compacting context")
            return
        if stage == "completed":
            record = data.get("record")
            if isinstance(record, dict):
                self._compaction = record
                post = record.get("post_tokens")
                if isinstance(post, int):
                    self._note_context_usage({"context_tokens": post})
            await self._mount(AssistantMessage(f"*{title or compaction_notice(None)}*"))
        elif stage == "failed":
            self.notify(title, severity="warning", markup=False)
            await self._mount(AssistantMessage(f"*{title}*"))

    async def _handle_status_event(self, data: dict[str, Any]) -> None:
        if data.get("kind") == CONTEXT_USAGE_KIND:
            self._note_context_usage(data)
            return
        if data.get("kind") == CONTEXT_COMPACTED_KIND:
            compaction = data.get("compaction")
            record = compaction if isinstance(compaction, dict) else None
            if record is not None:
                self._compaction = record
            await self._mount(AssistantMessage(f"*{compaction_notice(record)}*"))
            return
        if data.get("kind") == "subagent":
            identifier = str(data.get("id") or "")
            status = normalize_subagent_status(
                data,
                self._subagent_statuses.get(identifier),
            )
            if status is None:
                return
            self._subagent_statuses[status.id] = status
            tool = self._subagent_tools.get(status.id)
            work_run = await self._ensure_work_run()
            if tool is None:
                tool = ToolCallMessage(
                    "task",
                    {"description": status.task or "Survey"},
                    workspace=self.workspace,
                )
                self._subagent_tools[status.id] = tool
                await work_run.add_unit(tool)
            else:
                tool.args["description"] = status.task or "Survey"
                work_run.touch_unit(tool)
            if status.status == "running":
                if tool.status != "running":
                    tool.set_running()
            elif status.status == "success":
                tool.set_success(status.output)
            elif status.status == "cancelled":
                tool.set_cancelled(status.error or None)
                work_run.mark_failed()
            else:
                tool.set_error(status.error or "Subagent failed.")
                work_run.mark_failed()
            return
        if data.get("kind") == PLAN_READY_KIND:
            relative = str(data.get("file_path") or "")
            await self._mount(AssistantMessage(f"*Plan saved: `{relative}`*"))
            if self._turn_task is not None and relative:
                self._pending_plan = (relative, str(data.get("name") or relative))
            return
        if data.get("kind") == "plan_mode_switch":
            self.copper_mode = CopperMode.PLAN
            self.runtime.agent.mode = CopperMode.PLAN
            if self._plan_switch_tool is None:
                work_run = await self._ensure_work_run()
                self._plan_switch_tool = ToolCallMessage(
                    "task",
                    {"description": "Switched to Plan mode"},
                    workspace=self.workspace,
                )
                await work_run.add_unit(self._plan_switch_tool)
                self._plan_switch_tool.set_success()
            return
        if is_model_fallback_event(data):
            # Mirror the desktop client's system message: say which model answered.
            notice = model_fallback_notice(data, self.catalog)
            self.notify(notice, severity="warning", markup=False)
            await self._mount(AssistantMessage(f"*{notice}*"))
            return
        label = data.get("message") or data.get("status") or data.get("type")
        if label:
            self._update_status(str(label)[:120].replace("\n", " "))

    async def _command(self, value: str) -> None:
        command, _, argument = value.partition(" ")
        if command in {"/quit", "/exit"}:
            self.exit()
        elif command == "/btw":
            await self._btw_command(argument.strip())
        elif command == "/help":
            await self._mount(HelpCard(include_model=model_selector_enabled()))
        elif command == "/clear":
            await self._reset_transcript()
        elif command == "/copy":
            if self._last_assistant_content:
                pyperclip.copy(self._last_assistant_content)
                self.notify("Copied the last CopperPilot response.", markup=False)
            else:
                await self._mount(ErrorMessage("There is no assistant response to copy."))
        elif command == "/compact":
            await self._start_compaction(argument.strip() or None)
        elif command == "/context":
            context = self.runtime.agent.context
            sizes = await self._context_lines()
            await self._mount(
                AssistantMessage(
                    "\n".join(
                        [
                            *(f"- {line}" for line in sizes),
                            f"- Workspace: `{self.workspace}`",
                            f"- Thread: `{self.thread_id}`",
                            f"- CopperPilot mode: `{self.copper_mode.value}`",
                            f"- Agent: `{self.agent_selection.label()}`",
                            f"- Effort: `{self.copper_effort.value}`",
                            *(
                                [f"- Model: `{self._effective_model()}`"]
                                if model_selector_enabled()
                                else []
                            ),
                            f"- Approval: `{self.broker.mode.value}`",
                            f"- Schematic: `{context.schematic_path or 'none'}`",
                            f"- PCB: `{context.pcb_path or 'none'}`",
                        ]
                    )
                )
            )
        elif command == "/cwd":
            recent = recent_workspaces()
            if not recent:
                await self._mount(AssistantMessage("No recent project folders."))
                return
            choice = await self._wait_for_modal(
                ChoiceScreen(
                    "Switch project folder",
                    [(str(path), str(path)) for path in recent],
                )
            )
            if choice:
                workspace = Path(choice)
                self.workspace = workspace
                self.thread_id = generate_thread_id()
                self._context_usage = None
                self._compaction = None
                self.copper_effort = CopperEffort.BALANCED
                self.copper_model = None
                self.agent_selection = AgentSelection()
                self.broker.set_workspace(workspace)
                self.hooks = HookRunner(workspace, self.broker)
                self.runtime.agent.workspace = workspace
                self.runtime.agent.context = discover_workspace(workspace)
                self.runtime.agent.conversation_id = self.thread_id
                self.runtime.agent.effort = self.copper_effort
                self.runtime.agent.model = None
                self.query_one(ChatInput).set_cwd(workspace)
                self.query_one(StatusBar).set_workspace(workspace)
                remember_workspace(self.runtime.agent.context)
                await self._reset_transcript()
                self._load_skills()
                self._update_status()
        elif command == "/mode":
            choice = await self._wait_for_modal(
                ChoiceScreen(
                    "CopperPilot mode",
                    [(item.value, item.value.title()) for item in CopperMode],
                )
            )
            if choice:
                self.copper_mode = CopperMode(choice)
                self.runtime.agent.mode = self.copper_mode
                self.query_one(StatusBar).flash("mode")
                self._update_status()
        elif command == "/effort":
            choice = await self._wait_for_modal(
                ChoiceScreen(
                    "CopperPilot effort",
                    [(item.value, item.value.title()) for item in CopperEffort],
                )
            )
            if choice:
                self.copper_effort = CopperEffort(choice)
                self.runtime.agent.effort = self.copper_effort
                self.query_one(StatusBar).flash("effort")
                self._update_status()
        elif command == "/provider":
            await self._choose_provider(argument.strip().lower())
        elif command == "/model" and model_selector_enabled():
            await self._choose_model(argument.strip())
        elif command == "/build":
            if not argument:
                await self._mount(ErrorMessage("Usage: /build .copperpilot/plans/<name>.plan.md"))
                return
            try:
                plan = parse_plan(self.workspace / argument, self.workspace)
            except (OSError, ValueError) as exc:
                await self._mount(ErrorMessage(str(exc)))
                return
            self.runtime.agent.plan_context = plan
            self.runtime.agent.mode = CopperMode.AGENT
            self.copper_mode = CopperMode.AGENT
            await self._submit(f"Build the attached plan: {plan.name}")
        elif command == "/resume" and await self._unfinished_turn() is not None:
            await self._resume_turn()
        elif command in {"/resume", "/threads"}:
            await self.action_resume_thread()
        elif command == "/approval":
            if argument.strip().lower() == "shell":
                await self._choose_shell_approval()
            else:
                await self._choose_approval()
        elif command == "/tools":
            await self._mount(
                AssistantMessage(
                    "Local tools: read_file, write_file, edit_file, delete, "
                    "glob, grep, execute. CopperPilot aliases (bash, read, write, edit, "
                    "delete_file) are normalized by the hosted-protocol adapter."
                )
            )
        elif command == "/hooks":
            before = self.hooks.commands("before_turn")
            after = self.hooks.commands("after_turn")
            await self._mount(
                AssistantMessage(
                    f"Before-turn hooks: {len(before)}\n\nAfter-turn hooks: {len(after)}"
                )
            )
        elif command == "/feedback":
            await self._mount(
                AssistantMessage("Send CopperPilot feedback at https://copperpilot.ai.")
            )
        elif command == "/auth":
            action = argument.strip().lower()
            if action == "logout":
                clear_credential()
                self.runtime.agent.credential = None
                # The manifest and any in-flight sync belonged to the old
                # session; drop both instead of leaving a stale result (or a
                # misleading "sync failed") behind for the next request.
                self._load_skills()
                await self._mount(AssistantMessage("Logged out. Use `/auth login` to reconnect."))
            elif action == "login":
                try:
                    credential = await DeviceLogin(client_version=__version__).login()
                except Exception as exc:
                    await self._mount(ErrorMessage(str(exc)))
                else:
                    self.runtime.agent.credential = credential
                    self.runtime.agent._client = HostedChatClient(
                        credential.base_url,
                        credential.api_key,
                        credential.fingerprint,
                    )
                    # Re-sync now that there is a credential, clearing any
                    # previous "Not authenticated." failure automatically.
                    self._load_skills()
                    await self._mount(AssistantMessage("Authenticated with CopperPilot."))
            else:
                state = "authenticated" if self.runtime.agent.credential else "not authenticated"
                await self._mount(AssistantMessage(f"CopperPilot is {state}."))
        elif command == "/tokens":
            credential = self.runtime.agent.credential
            if credential is None:
                await self._mount(ErrorMessage("Not authenticated."))
            else:
                try:
                    limits = await token_limits(credential)
                except Exception as exc:
                    await self._mount(ErrorMessage(str(exc)))
                else:
                    content = (
                        "```json\n" + json.dumps(limits, indent=2, default=str) + "\n```"
                        if argument.strip().lower() == "json"
                        else format_token_limits(limits)
                    )
                    await self._mount(AssistantMessage(content))
        elif command == "/update":
            try:
                update = await check_for_update()
            except Exception as exc:
                await self._mount(ErrorMessage(str(exc)))
            else:
                message = (
                    f"CopperPilot CLI {update.latest} is available."
                    + (
                        f"\n\n`{update.feature_notice.replace('`', chr(39))}`"
                        if update.feature_notice
                        else ""
                    )
                    + "\n\nRun `copper-pilot update`."
                    if update.available
                    else f"CopperPilot CLI {update.current} is current."
                )
                await self._mount(AssistantMessage(message))
        elif command == "/skills":
            if argument.strip().lower() == "retry":
                self._load_skills()
                self.notify("Retrying local skill sync…", markup=False)
            elif self._skill_manifest_state == "failed":
                await self._mount(
                    ErrorMessage(
                        f"Local skills sync failed: {self._skill_manifest_error}. "
                        "Type /skills retry to try again."
                    )
                )
            elif self._skill_manifest_state == "pending":
                await self._mount(AssistantMessage("Local skills are syncing…"))
            elif self._skills:
                await self._mount(
                    AssistantMessage(f"{len(self._skills)} local skill(s) synced and ready.")
                )
            else:
                await self._mount(AssistantMessage("No local skills found in .copperpilot/skills."))
        elif command == "/theme":
            await self._choose_theme(argument.strip().lower())
        elif command == "/version":
            await self._mount(AssistantMessage(f"CopperPilot CLI {__version__}"))
        elif argument:
            await self._mount(ErrorMessage(f"Unknown command: {value}"))
        else:
            await self._mount(ErrorMessage(f"Unknown command: {command}"))

    async def _start_compaction(self, focus: str | None) -> None:
        """``/compact [focus]``: summarize older messages; the transcript is unchanged."""
        if self._turn_task and not self._turn_task.done():
            self.notify("A turn is already running.", severity="warning", markup=False)
            return
        if self.agent_selection.is_byo:
            # The user's own agent compacts its own context (no CopperPilot compaction).
            sessions = getattr(self.runtime.agent, "agent_sessions", None)
            if sessions is None:
                return
            self._update_status("Compacting the agent's context")
            outcome = await sessions.compact(self.thread_id)
            self._update_status()
            await self._mount(AssistantMessage(f"*{outcome}*"))
            return
        if await self._unfinished_turn() is not None:
            await self._mount(
                ErrorMessage(
                    "This chat has an unfinished turn. Type /resume (or “continue”) "
                    "to finish it before compacting."
                )
            )
            return
        agent = self.runtime.agent
        if getattr(agent, "credential", None) is None or not hasattr(agent, "acompact"):
            await self._mount(ErrorMessage("Log in to CopperPilot to compact the context."))
            return
        workers = active_workers(self.workspace)
        warned = self._compact_warned_at
        if workers and (warned is None or monotonic() - warned > COMPACT_CONFIRM_SECONDS):
            self._compact_warned_at = monotonic()
            await self._mount(AssistantMessage(f"*{active_workers_notice(workers)}*"))
            return
        self._compact_warned_at = None
        self._turn_task = asyncio.create_task(self._compact(focus))
        try:
            await self._turn_task
        except asyncio.CancelledError:
            self.notify("Compaction cancelled.", severity="warning", markup=False)
        finally:
            self._turn_task = None

    async def _compact(self, focus: str | None) -> None:
        await self._start_loading()
        self._update_status("Compacting context")
        try:
            state = await self.runtime.aget_state(self._config())
            values = dict(getattr(state, "values", {}) or {})
            result = await compact_history(
                self.runtime.agent,
                values,
                trigger="manual",
                model=turn_model(self.catalog, self.copper_effort, self.copper_model),
                instructions=focus,
                workspace=self.workspace,
                policy=self.catalog.context_policy,
            )
            await self.runtime.aupdate_state(self._config(), result.updates, as_node="copper_pilot")
        except NothingToCompact as exc:
            await self._mount(AssistantMessage(str(exc)))
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - shown to the user; history is unchanged
            logger.warning("Compaction failed (%s): %s", type(exc).__name__, exc)
            await self._mount(ErrorMessage(f"Could not compact the context: {exc}"))
            return
        finally:
            await self._stop_loading()
        self._compaction = result.record
        self._note_context_usage(result.updates.get(USAGE_KEY))
        await self._mount(AssistantMessage(f"*{compaction_notice(result.record)}*"))

    async def _context_lines(self) -> list[str]:
        """``/context`` size lines; counts the context when there is no fresh measurement."""
        try:
            state = await self.runtime.aget_state(self._config())
            values = dict(getattr(state, "values", {}) or {})
        except Exception as exc:  # noqa: BLE001 - the workspace lines still answer
            logger.info("Context state unavailable (%s)", type(exc).__name__)
            values = {}
        usage = stored_usage(values) or self._context_usage
        if usage is not None:
            values[USAGE_KEY] = usage
        model = turn_model(self.catalog, self.copper_effort, self.copper_model)
        used = usage.get("context_tokens") if usage else None
        breakdown: dict[str, Any] | None = None
        estimated = False
        agent = self.runtime.agent
        stale = usage is None or (usage.get("model") and usage.get("model") != model)
        if stale and getattr(agent, "credential", None) is not None:
            try:
                counted = await count_context(agent, values, model=model, workspace=self.workspace)
            except Exception as exc:  # noqa: BLE001 - shown without a breakdown
                logger.info("Context count unavailable (%s)", type(exc).__name__)
            else:
                parsed = parse_context_usage(
                    {
                        "context_tokens": counted.get("estimated_tokens"),
                        "context_limit": counted.get("context_limit"),
                        "auto_compact_at": counted.get("auto_compact_at"),
                    }
                )
                if parsed is not None:
                    used, estimated = parsed["context_tokens"], True
                    values[USAGE_KEY] = parsed
                raw = counted.get("breakdown")
                breakdown = raw if isinstance(raw, dict) else None
        return describe_context(
            used=used,
            limit=context_limit(values, self.catalog, self.copper_effort, self.copper_model),
            auto_compact_at=auto_compact_threshold(
                values, self.catalog, self.copper_effort, self.copper_model
            ),
            record=current_compaction(values) or self._compaction,
            breakdown=breakdown,
            estimated=estimated,
        )

    def _live_turn(self) -> LiveTurn:
        running = self._turn_task is not None and not self._turn_task.done()
        loading = self._loading
        tools = [
            LiveTool(tool.tool_name, snapshot_args(tool.args), tool.status)
            for tool in list(self._tools.values())[self._turn_tool_start :]
        ]
        return LiveTurn(
            running=running,
            query=self._turn_query,
            status=loading.status_text if loading is not None else self._turn_state.status,
            elapsed_s=(
                int(monotonic() - loading.started_at - loading.paused_total)
                if loading is not None
                else None
            ),
            text=self._last_assistant_content,
            tools=tools if running else [],
            subagents=(
                [(item.task, item.status) for item in self._subagent_statuses.values()]
                if running
                else []
            ),
        )

    async def _btw_history(self) -> list[Any]:
        try:
            state = await self.runtime.aget_state(self._config())
        except Exception as exc:
            logger.warning("Side question could not read the thread (%s)", type(exc).__name__)
            return []
        messages = (getattr(state, "values", {}) or {}).get("messages", [])
        return list(messages) if isinstance(messages, list) else []

    async def _btw_command(self, question: str) -> None:
        panel = self.query_one(BtwPanel)
        if not question:
            if self._btw.latest() is not None:
                self._show_btw_entry()
            else:
                panel.show_local(live_snapshot(self._live_turn()))
            self._open_btw()
            return
        if len(self._btw_tasks) >= MAX_IN_FLIGHT:
            self.notify(
                "Wait for a side answer before asking another.",
                severity="warning",
                markup=False,
            )
            return
        snapshot = live_snapshot(self._live_turn())
        earlier = self._btw.completed()
        entry = self._btw.add(question)
        self._cancel_trimmed_btw_tasks()
        self._show_btw_entry()
        self._open_btw()
        task = asyncio.create_task(self._answer_btw(entry.id, question, snapshot, earlier))
        self._btw_tasks.add(task)
        self._btw_task_by_id[entry.id] = task
        task.add_done_callback(self._forget_btw_task)

    async def _answer_btw(
        self, entry_id: int, question: str, snapshot: str, earlier: list[Any]
    ) -> None:
        agent = self.runtime.agent
        context = getattr(agent, "context", None)
        failed = False
        try:
            request = build_side_request(
                question,
                history=await self._btw_history(),
                snapshot=snapshot,
                earlier=earlier,
                workspace=self.workspace,
                schematic_path=getattr(context, "schematic_path", None),
                pcb_path=getattr(context, "pcb_path", None),
            )
            answer = await self._btw_runner(getattr(agent, "credential", None), request)
        except SideQuestionError as exc:
            failed, answer = True, str(exc)
        except Exception as exc:
            logger.warning("Side question failed (%s)", type(exc).__name__)
            failed, answer = True, f"{type(exc).__name__}: {exc}"
        entry = self._btw.resolve(entry_id, answer, failed=failed)
        if entry is None or not self.is_running:
            return
        panels = self.query(BtwPanel)
        if not panels:
            return
        current = self._btw.current()
        if panels.first().is_open:
            if current is not None and current.id == entry_id:
                self._show_btw_entry()
        else:
            self.notify("Side question finished. Type /btw to view.", markup=False)

    def _show_btw_entry(self) -> None:
        entry = self._btw.current()
        if entry is None:
            return
        self.query_one(BtwPanel).show_entry(
            question=entry.question,
            answer=entry.answer,
            status=entry.status,
            position=self._btw.index + 1,
            total=len(self._btw),
            earlier=[item.question for item in self._btw.earlier_than_current(3)],
        )

    def _open_btw(self) -> None:
        focus = not self.query(ApprovalMenu) and not isinstance(self.screen, ModalScreen)
        self.query_one(BtwPanel).open(focus=focus)

    def _close_btw(self) -> None:
        self.query_one(BtwPanel).close()
        self.query_one(ChatInput).focus()

    def _forget_btw_task(self, task: asyncio.Task[None]) -> None:
        self._btw_tasks.discard(task)
        for entry_id, current in list(self._btw_task_by_id.items()):
            if current is task:
                del self._btw_task_by_id[entry_id]

    def _cancel_trimmed_btw_tasks(self) -> None:
        """A question pushed out of the history should not keep its request running."""
        live = {entry.id for entry in self._btw.entries}
        for entry_id, task in list(self._btw_task_by_id.items()):
            if entry_id not in live:
                task.cancel()

    def _cancel_btw_tasks(self) -> None:
        for task in list(self._btw_tasks):
            task.cancel()
        self._btw_tasks.clear()
        self._btw_task_by_id.clear()

    def _clear_btw(self) -> None:
        self._cancel_btw_tasks()
        self._btw.clear()

    @on(ChatInput.DismissBtw)
    def dismiss_btw(self) -> None:
        self._close_btw()

    @on(BtwPanel.Closed)
    def btw_closed(self) -> None:
        self._close_btw()

    @on(BtwPanel.Navigate)
    def btw_navigate(self, event: BtwPanel.Navigate) -> None:
        if event.delta < 0:
            self._btw.older()
        else:
            self._btw.newer()
        self._show_btw_entry()

    @on(BtwPanel.Copy)
    def btw_copy(self) -> None:
        entry = self._btw.current()
        if entry is None or not entry.answer:
            return
        try:
            pyperclip.copy(entry.answer)
        except pyperclip.PyperclipException:
            self.notify("Clipboard is unavailable.", severity="warning", markup=False)
            return
        self.notify("Copied the side answer.", markup=False)

    @on(BtwPanel.Clear)
    def btw_clear(self) -> None:
        self._clear_btw()
        self.query_one(BtwPanel).show_local(live_snapshot(self._live_turn()))
        self.notify("Cleared side questions.", markup=False)

    @on(BtwPanel.TypeThrough)
    def btw_type_through(self, event: BtwPanel.TypeThrough) -> None:
        area = self.query_one(ChatInput).query_one(TextArea)
        area.focus()
        area.insert(event.character)

    async def _choose_theme(self, requested: str) -> None:
        names = copper_theme.theme_names()
        if requested:
            if requested not in names:
                await self._mount(
                    ErrorMessage(f"Unknown theme: {requested}. Choose one of: {', '.join(names)}")
                )
                return
            choice: str | None = requested
        else:
            current = copper_theme.active_theme()
            choice = await self._wait_for_modal(
                ChoiceScreen(
                    "Theme",
                    [
                        (
                            name,
                            f"{copper_theme.THEME_LABELS[name]}"
                            f"{' (current)' if name == current else ''}",
                        )
                        for name in names
                    ],
                )
            )
        if not choice:
            return
        self.apply_copper_theme(choice)
        self.notify(f"Theme: {choice}", markup=False)

    async def _choose_approval(self) -> None:
        choice = await self._wait_for_modal(
            ChoiceScreen(
                "Local approval mode",
                [(item.value, item.value.title()) for item in ApprovalMode],
            )
        )
        if choice:
            await self._activate_approval(ApprovalMode(choice))

    async def _choose_shell_approval(self) -> None:
        normal, dangerous = shell_auto_allow_settings()
        choice = await self._wait_for_modal(
            ChoiceScreen(
                f"Auto shell settings (normal={'ON' if normal else 'OFF'}, "
                f"dangerous={'ON' if dangerous else 'OFF'})",
                [
                    ("safe", "Normal shell ON; dangerous shell OFF"),
                    ("manual", "All shell commands require approval"),
                    ("unrestricted", "Normal and dangerous shell ON"),
                ],
            )
        )
        if not choice:
            return
        normal = choice in {"safe", "unrestricted"}
        dangerous = choice == "unrestricted"
        save_shell_auto_allow_settings(normal=normal, dangerous=dangerous)
        self.broker.set_shell_auto_allow(normal=normal, dangerous=dangerous)
        self.notify("Auto shell settings updated.", markup=False)

    async def _activate_approval(self, mode: ApprovalMode) -> ApprovalMode:
        if mode is ApprovalMode.AUTO and not auto_notice_acknowledged():
            accepted = await self._wait_for_modal(
                ChoiceScreen(
                    "Auto allows routine in-workspace edits and normal shell commands. "
                    "Deletes, sensitive files, external paths, and dangerous shell commands "
                    "still require approval.",
                    [
                        ("cancel", "Stay in Manual"),
                        ("enable", "Enable Auto (normal shell ON, dangerous shell OFF)"),
                    ],
                )
            )
            if accepted != "enable":
                mode = ApprovalMode.MANUAL
            else:
                save_shell_auto_allow_settings(normal=True, dangerous=False)
                self.broker.set_shell_auto_allow(normal=True, dangerous=False)
                acknowledge_auto_notice()
        if mode is ApprovalMode.YOLO and not yolo_acknowledged():
            accepted = await self._wait_for_modal(
                ChoiceScreen(
                    "YOLO executes local side effects without review. Continue?",
                    [("no", "Stay in Manual"), ("yes", "I understand; enable YOLO")],
                )
            )
            if accepted != "yes":
                mode = ApprovalMode.MANUAL
            else:
                acknowledge_yolo()
        self.broker.mode = mode
        if mode is not ApprovalMode.YOLO:
            save_approval_mode(mode)
        self._update_status()
        return mode

    def _text_inside_approval(self) -> bool:
        """True when the approval reason field is focused, so its own keys should run."""
        focused = self.focused
        if not isinstance(focused, (Input, TextArea)):
            return False
        parent = focused.parent
        while parent is not None:
            if isinstance(parent, ApprovalMenu):
                return True
            parent = parent.parent
        return False

    async def action_cycle_mode(self) -> None:
        # Modals still use shift+tab to move focus. SkipAction lets that binding run.
        if isinstance(self.screen, ModalScreen):
            raise SkipAction()
        if self._text_inside_approval():
            raise SkipAction()
        if list(self.query(ApprovalMenu)):
            return
        self.copper_mode = CopperMode(next_mode(self.copper_mode.value))
        self.runtime.agent.mode = self.copper_mode
        self.query_one(StatusBar).flash("mode")
        self._update_status()

    async def action_cycle_effort(self) -> None:
        if isinstance(self.screen, ModalScreen):
            raise SkipAction()
        if self._text_inside_approval():
            raise SkipAction()
        if list(self.query(ApprovalMenu)):
            return
        self.copper_effort = CopperEffort(next_effort(self.copper_effort.value))
        self.runtime.agent.effort = self.copper_effort
        self.query_one(StatusBar).flash("effort")
        self._update_status()

    async def action_cycle_approval(self) -> None:
        if isinstance(self.screen, ModalScreen):
            return
        menus = list(self.query(ApprovalMenu))
        if menus:
            menus[-1].focus()
            return
        order = [ApprovalMode.MANUAL, ApprovalMode.AUTO, ApprovalMode.YOLO]
        mode = order[(order.index(self.broker.mode) + 1) % len(order)]
        await self._activate_approval(mode)

    async def action_resume_thread(self) -> None:
        choice = await self._wait_for_modal(
            ThreadSelectorScreen(
                current_thread=self.thread_id,
                filter_cwd=str(self.workspace),
            )
        )
        if choice and choice != self.thread_id:
            self.thread_id = choice
            self.runtime.agent.conversation_id = choice
            await self._reset_transcript()
            await self._hydrate()

    async def request_approval(self, request: ApprovalRequest) -> bool:
        tool = self._tools.get(request.tool_call_id)
        if tool:
            tool.set_awaiting_approval()
        if self._loading is not None:
            self._loading.pause()
        composer = self.query_one(ChatInput)
        if composer.query_one(TextArea).has_focus:
            self._update_status("Waiting for typing to finish…")
            await composer.wait_until_typing_idle()
            self._update_status()
        decision: ApprovalDecision | None = None
        try:
            while True:
                menu = ApprovalMenu(request, self.workspace)
                await self._mount(menu)
                try:
                    decision = await menu.wait()
                finally:
                    if menu.is_mounted:
                        await menu.remove()
                if not isinstance(decision, ApprovalDecision) or decision.type != "auto":
                    break
                if await self._activate_approval(ApprovalMode.AUTO) is ApprovalMode.AUTO:
                    break
        finally:
            if self._loading is not None:
                self._loading.resume()
            if composer.is_mounted and composer.query(TextArea):
                composer.focus()
        if not isinstance(decision, ApprovalDecision):
            if tool:
                tool.set_rejected()
            return False
        if decision.type == "auto":
            # The mode was activated inside the loop so cancelling its notice
            # leaves this approval pending instead of approving by accident.
            assert self.broker.mode is ApprovalMode.AUTO
        if decision.type in {"approve", "auto"}:
            if tool:
                tool.set_running()
            return True
        if tool:
            tool.set_rejected(decision.reason)
        return False

    async def request_question(self, arguments: Any) -> Any:
        questions = arguments.get("questions") if isinstance(arguments, dict) else None
        if isinstance(questions, list) and questions:
            answers: list[dict[str, Any]] = []
            for row in questions:
                if not isinstance(row, dict):
                    continue
                prompt = str(row.get("question") or row.get("prompt") or "")
                answer = await self._wait_for_modal(QuestionScreen(prompt))
                answers.append({"question": prompt, "answer": answer or ""})
            return {"answers": answers}
        prompt = (
            str(arguments.get("question") or arguments.get("prompt") or "")
            if isinstance(arguments, dict)
            else str(arguments)
        )
        options = (
            [
                str(option).strip()
                for option in arguments.get("options", [])
                if isinstance(option, str) and option.strip()
            ]
            if isinstance(arguments, dict) and isinstance(arguments.get("options"), list)
            else []
        )
        if options:
            choice = await self._wait_for_modal(
                ChoiceScreen(
                    prompt,
                    [
                        *((f"option:{index}", option) for index, option in enumerate(options)),
                        ("custom", "Something else…"),
                        ("skip", "Skip"),
                    ],
                )
            )
            if choice == "skip" or choice is None:
                return {"status": "skipped"}
            if choice == "custom":
                answer = await self._wait_for_modal(QuestionScreen(prompt))
                if not answer:
                    return {"status": "skipped"}
                return {"status": "answered", "answer": answer, "source": "custom"}
            if isinstance(choice, str) and choice.startswith("option:"):
                index = int(choice.partition(":")[2])
                return {
                    "status": "answered",
                    "answer": options[index],
                    "source": "option",
                }
        answer = await self._wait_for_modal(QuestionScreen(prompt))
        if not answer:
            return {"status": "skipped"}
        return {"status": "answered", "answer": answer, "source": "custom"}

    async def action_cancel_or_quit(self) -> None:
        if self._turn_task and not self._turn_task.done():
            self._cancel_requested = True
            try:
                await self.runtime.acancel()
            except Exception as exc:
                logger.warning("Hosted cancellation failed (%s)", type(exc).__name__)
            finally:
                self._turn_task.cancel()
                if isinstance(self.screen, ModalScreen):
                    self.screen.dismiss(None)
                await self.broker.cancel_all()
        else:
            self.exit()

    async def action_paste_or_attach(self) -> None:
        image = await asyncio.to_thread(get_clipboard_image)
        area = self.query_one(ChatInput).query_one(TextArea)
        if image is not None:
            image.placeholder = f"[image {len(self._pending_media) + 1}]"
            self._pending_media.append(image)
            area.insert(image.placeholder + " ")
            self.notify("Attached clipboard image.", markup=False)
            return
        try:
            text = await asyncio.to_thread(pyperclip.paste)
        except pyperclip.PyperclipException:
            return
        if text:
            area.insert(str(text))
