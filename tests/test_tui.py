from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Input, OptionList, Static, TextArea

import copper_pilot_cli.copper_app as copper_app_module
import copper_pilot_cli.copper_widgets as copper_widgets_module
from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.copper_app import (
    ChoiceScreen,
    CopperPilotApp,
    QuestionScreen,
    _await_worker_shielded,
)
from copper_pilot_cli.copper_presentation import (
    ChatScroll,
    HelpCard,
    LoadingWidget,
    StatusBar,
    TurnPhase,
    WelcomeBanner,
)
from copper_pilot_cli.copper_protocol import CopperEffort, CopperMode
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest, LocalToolBroker
from copper_pilot_cli.copper_widgets import (
    MAX_WIDGET_TEXT,
    ApprovalMenu,
    AssistantMessage,
    ChatInput,
    ComposerTextArea,
    ErrorMessage,
    ReasoningMessage,
    ThreadSelectorScreen,
    ToolCallMessage,
    ToolGroupSummary,
    UserMessage,
    WorkRunGroup,
    format_work_duration,
)


class FakeAgent:
    credential = None
    mode = CopperMode.AGENT
    workflow = None
    skill_manifest_id = None
    plan_context = None
    runtime_context = None


class FakeRuntime:
    def __init__(self) -> None:
        self.agent = FakeAgent()
        self.cancelled = False

    def config(self, thread_id, workspace):
        return {"configurable": {"thread_id": thread_id}}

    async def aget_state(self, _config):
        return SimpleNamespace(values={})

    async def acancel(self):
        self.cancelled = True

    async def astream(self, _values, _config):
        yield (), "custom", {"type": "copper.text", "data": "chat response"}


async def _wait_until(pilot, predicate, *, seconds: float = 2) -> None:
    """Advance the event loop until `predicate()` is true.

    Avoid `pilot.pause()` here: its `_wait_for_screen()` can deadlock with
    cancelled-turn widget teardown (`AwaitRemove` / prune).
    """
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.02)
            screen = getattr(pilot.app, "screen", None)
            if screen is not None:
                screen._on_timer_update()


@pytest.mark.asyncio
async def test_tui_mounts_branded_composer_and_status(tmp_path) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL),
        tmp_path,
        "thread",
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        composer = app.query_one(ChatInput)
        assert app.theme == "copper-pilot"
        assert app.current_theme.dark is True
        assert app.current_theme.primary.lower() == "#ea580c"
        status = str(app.query_one(StatusBar).render())
        assert "agent" in status
        assert "shift+tab" in status
        assert "balanced" in status
        assert "ctrl+e" in status
        assert "/help" in status
        welcome = str(app.query_one(WelcomeBanner).render())
        assert "CopperPilot" in welcome
        assert "hardware design agent" in welcome
        assert "quick start" in welcome
        assert "/help" in welcome
        assert "╭" not in welcome
        assert str(composer.query_one("#tip-line").render()).startswith("tip  ")
        assert composer.query_one("#rule-top").render().plain == "─" * 120
        assert app.query_one(TextArea).placeholder == "What are we building today?"
        assert "↻" in str(composer.query_one(".prompt-caret").render())
        assert composer.has_class("-mode-agent")
        await pilot.press("shift+tab")
        await pilot.pause()
        assert app.copper_mode is CopperMode.PLAN
        assert composer.has_class("-mode-plan")
        assert "plan" in str(app.query_one(StatusBar).render())
        await pilot.press("ctrl+e")
        await pilot.pause()
        assert app.copper_effort is CopperEffort.INTELLIGENCE
        assert "intelligent" in str(app.query_one(StatusBar).render())
        assert list(app.query(WelcomeBanner))
        assert "ctx" not in status
        assert any(entry.name == "/mode" for entry in composer.commands)


@pytest.mark.asyncio
async def test_composer_border_follows_plan_mode_and_yolo(tmp_path) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL),
        tmp_path,
        "thread",
        mode=CopperMode.PLAN,
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        composer = app.query_one(ChatInput)
        assert composer.has_class("-mode-plan")
        assert "plan" in str(app.query_one(StatusBar).render())
        assert "✎" in str(composer.query_one(".prompt-caret").render())
        app.broker.mode = ApprovalMode.YOLO
        app._update_status()
        await pilot.pause()
        assert composer.has_class("-mode-plan")
        assert composer.has_class("-approval-yolo")
        assert "plan" in str(app.query_one(StatusBar).render())


@pytest.mark.asyncio
async def test_mouse_up_defers_selection_copy_for_active_screen(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        with patch.object(copper_app_module, "copy_selection_to_clipboard") as copy:
            await pilot.click(WelcomeBanner)
            await pilot.pause()
        copy.assert_called_with(app, screen=app.screen)


@pytest.mark.asyncio
async def test_composer_submits_on_enter(tmp_path) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path),
        tmp_path,
        "thread",
    )
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "hello"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
    assert submitted == ["hello"]


@pytest.mark.asyncio
async def test_real_composer_submission_streams_without_app_state_collision(tmp_path) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path),
        tmp_path,
        "thread",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "hello"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app._turn_task is None
        assert list(app.query(AssistantMessage))[-1].content == "chat response"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "event"),
    [
        ("reasoning", {"type": "copper.reasoning", "data": "thinking"}),
        ("assistant", {"type": "copper.text", "data": "answer"}),
        (
            "tool",
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "read-1",
                    "tool_name": "read_file",
                    "arguments": {"file_path": "board.kicad_sch"},
                },
            },
        ),
    ],
)
async def test_stream_events_do_not_steal_user_scroll_position(tmp_path, name, event) -> None:
    del name
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 24)) as pilot:
        for index in range(30):
            await app._mount(UserMessage(f"old message {index}"))
        await pilot.pause()
        chat = app.query_one(ChatScroll)
        assert chat.max_scroll_y > 0
        chat.scroll_end(animate=False, immediate=True)
        chat.release_anchor()
        chat.scroll_home(animate=False, immediate=True)
        await pilot.pause()

        await app._custom_event(event)
        await pilot.pause()
        await pilot.pause()

        assert chat.scroll_y == 0


@pytest.mark.asyncio
async def test_active_bottom_follow_tracks_output_until_user_scrolls(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 24)) as pilot:
        for index in range(30):
            await app._mount(UserMessage(f"old message {index}"))
        chat = app.query_one(ChatScroll)
        chat.anchor()
        await app._custom_event({"type": "copper.reasoning", "data": "thinking"})
        await pilot.pause()
        await pilot.pause()
        assert chat.scroll_y == chat.max_scroll_y


@pytest.mark.asyncio
async def test_loading_removal_does_not_rearm_released_scroll(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 24)) as pilot:
        for index in range(30):
            await app._mount(UserMessage(f"old message {index}"))
        chat = app.query_one(ChatScroll)
        chat.anchor()
        await app._start_loading()
        await pilot.pause()
        chat.release_anchor()
        chat.scroll_home(animate=False, immediate=True)
        await pilot.pause()

        await app._stop_loading()
        await pilot.pause()

        assert chat.scroll_y == 0
        assert chat._follow_bottom_when_scrollable is False


@pytest.mark.asyncio
async def test_short_transcript_stays_top_aligned_while_following(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 40)) as pilot:
        chat = app.query_one(ChatScroll)
        chat.anchor()
        await app._custom_event({"type": "copper.reasoning", "data": "thinking"})
        await pilot.pause()
        assert chat.max_scroll_y == 0
        assert chat.scroll_y == 0


@pytest.mark.asyncio
async def test_loading_widget_occupies_a_single_transcript_line(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 40)) as pilot:
        await app._start_loading()
        await pilot.pause()
        assert app._loading is not None
        assert app._loading.region.height == 1


@pytest.mark.asyncio
async def test_starting_a_turn_in_a_short_chat_creates_no_scrollback(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 40)) as pilot:
        chat = app.query_one(ChatScroll)
        chat.anchor()
        await app._mount(UserMessage("hello"))
        await app._start_loading()
        await pilot.pause()
        assert chat.max_scroll_y == 0
        assert chat.scroll_y == 0

        await app._custom_event({"type": "copper.reasoning", "data": "thinking"})
        await pilot.pause()
        assert chat.max_scroll_y == 0
        assert chat.scroll_y == 0


@pytest.mark.asyncio
async def test_thread_picker_filter_row_does_not_crowd_the_thread_list(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 40)) as pilot:
        app.push_screen(ThreadSelectorScreen(None, filter_cwd=str(tmp_path)))
        await pilot.pause()
        await pilot.pause()
        screen = app.screen
        box = screen.query_one("#thread-box").region.height
        assert screen.query_one(Horizontal).region.height <= 3
        assert screen.query_one("#threads", OptionList).region.height > box // 2


@pytest.mark.asyncio
async def test_thread_picker_starts_on_list_and_supports_keyboard_selection(
    tmp_path, monkeypatch
) -> None:
    async def threads(**_kwargs):
        return [
            {
                "thread_id": "thread",
                "message_count": 1,
                "updated_at": "2026-10-14",
                "initial_prompt": "Current",
            },
            {
                "thread_id": "resumed-thread",
                "message_count": 2,
                "updated_at": "2026-10-14",
                "initial_prompt": "Target",
            },
        ]

    monkeypatch.setattr(copper_widgets_module, "list_threads", threads)
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 40)) as pilot:
        resume = asyncio.create_task(app.action_resume_thread())
        await _wait_until(
            pilot,
            lambda: (
                isinstance(app.screen, ThreadSelectorScreen)
                and app.screen.query_one("#threads", OptionList).option_count == 2
            ),
        )
        options = app.screen.query_one("#threads", OptionList)
        assert options.has_focus
        assert options.highlighted == 0
        await pilot.press("down")
        assert options.highlighted == 1
        await pilot.press("tab")
        assert app.screen.query_one("#thread-filter", Input).has_focus
        await pilot.press("shift+tab", "enter")
        await resume
        assert app.thread_id == "resumed-thread"


@pytest.mark.asyncio
async def test_mode_command_opens_and_resolves_modal_from_input_handler(tmp_path) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path),
        tmp_path,
        "thread",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "/mode"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        options = app.screen.query_one(OptionList)
        assert options.has_focus
        assert options.highlighted == 0
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.copper_mode is CopperMode.PLAN
        assert app.query_one(TextArea).has_focus


@pytest.mark.asyncio
async def test_effort_command_is_thread_state_and_updates_agent(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "/effort"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        options = app.screen.query_one(OptionList)
        assert options.has_focus
        assert options.highlighted == 0
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.copper_effort is CopperEffort.INTELLIGENCE
        assert app.runtime.agent.effort is CopperEffort.INTELLIGENCE
        assert app.query_one(TextArea).has_focus


@pytest.mark.usefixtures("model_selector_enabled")
@pytest.mark.asyncio
async def test_model_command_picks_a_model_and_selects_intelligence(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "/model"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        options = app.screen.query_one(OptionList)
        assert options.has_focus
        assert options.option_count == 8
        # Auto leads, then the Gemini models; GPT-6.1 Sol is the last entry.
        await pilot.press("down", "down", "down", "down", "down", "down", "down", "enter")
        await pilot.pause()
        assert app.copper_model == "gpt-6.1-sol"
        assert app.copper_effort is CopperEffort.INTELLIGENCE
        assert app.runtime.agent.model == "gpt-6.1-sol"
        assert app.runtime.agent.effort is CopperEffort.INTELLIGENCE
        assert app.query_one(TextArea).has_focus

        # Direct ids skip the modal; unknown ids are rejected without changing state.
        area = app.query_one(TextArea)
        area.text = "/model Claude-Sonnet-5-5"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.copper_model == "claude-sonnet-5-5"
        area.text = "/model turbo"
        await pilot.press("enter")
        await pilot.pause()
        assert app.copper_model == "claude-sonnet-5-5"
        assert "Unknown model 'turbo'" in str(list(app.query(ErrorMessage))[-1].render())


@pytest.mark.usefixtures("model_selector_enabled")
@pytest.mark.asyncio
async def test_model_fallback_event_posts_a_notice(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)):
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {
                    "kind": "model_fallback",
                    "from_model": "claude-opus-5-5",
                    "to_model": "gemini-4-argon",
                    "message": "Claude Opus 5.5 is unavailable right now. Switched to Argon.",
                },
            }
        )
        assert "Switched to Argon" in list(app.query(AssistantMessage))[-1].content


@pytest.mark.asyncio
async def test_model_command_and_names_are_hidden_while_the_selector_is_off(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "/model claude-opus-5-5"
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, ChoiceScreen)
        assert app.copper_model is None
        assert app.copper_effort is CopperEffort.BALANCED
        assert "Unknown command" in str(list(app.query(ErrorMessage))[-1].render())
        area = app.query_one(TextArea)
        area.text = "/help"
        await pilot.press("enter")
        await pilot.pause()
        assert "/model" not in str(app.query_one(HelpCard).render())
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {
                    "kind": "model_fallback",
                    "from_model": "gemini-4-argon",
                    "to_model": "gemini-3.8-flash",
                    "message": "Google Gemini 4 Argon is unavailable right now.",
                },
            }
        )
        notice = list(app.query(AssistantMessage))[-1].content
        assert "Gemini" not in notice
        assert "backup model" in notice


@pytest.mark.asyncio
async def test_subagent_status_reuses_task_row_and_ignores_keepalive(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {
                    "kind": "subagent",
                    "id": "worker-1",
                    "task": "Audit power",
                    "status": "running",
                },
            }
        )
        row = app._subagent_tools["worker-1"]
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {"kind": "subagent", "id": "worker-1", "status": "keepalive"},
            }
        )
        assert app._subagent_tools["worker-1"] is row
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {
                    "kind": "subagent",
                    "id": "worker-1",
                    "status": "success",
                    "output": "Evidence",
                },
            }
        )
        await pilot.pause()
        assert row.canonical_name == "task"
        assert row.status == "success"
        assert row.output == "Evidence"
        assert len(app._subagent_tools) == 1


@pytest.mark.asyncio
async def test_plan_switch_updates_mode_once(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    event = {"type": "copper.status_event", "data": {"kind": "plan_mode_switch"}}
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(event)
        await app._custom_event(event)
        await pilot.pause()
        assert app.copper_mode is CopperMode.PLAN
        assert app.runtime.agent.mode is CopperMode.PLAN
        assert app._plan_switch_tool is not None
        assert len([row for row in app.query(ToolCallMessage) if row.tool_name == "task"]) == 1


@pytest.mark.asyncio
async def test_untrusted_hosted_events_render_as_literal_text(tmp_path) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path),
        tmp_path,
        "thread",
    )
    malformed = "[/ETH_TRD2_N]"
    async with app.run_test(size=(120, 40)) as pilot:
        await app._custom_event({"type": "copper.text", "data": malformed})
        await app._custom_event({"type": "copper.reasoning", "data": malformed})
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "tool-1",
                    "tool_name": "read_file",
                    "arguments": {"file_path": malformed},
                },
            }
        )
        await app._custom_event(
            {
                "type": "copper.tool_result",
                "data": {"tool_call_id": "tool-1", "result": {"result": malformed}},
            }
        )
        await app._custom_event({"type": "copper.error", "data": malformed})
        await app._custom_event({"type": "copper.status", "data": malformed})
        await app._custom_event({"type": "copper.status_event", "data": {"message": malformed}})
        await app._custom_event({"type": "copper.usage", "data": {"tokens_output": 42}})
        await pilot.pause()

        assert malformed in list(app.query(ReasoningMessage))[-1].content
        assert malformed in list(app.query(AssistantMessage))[-1].content
        assert malformed in list(app.query(ToolCallMessage))[-1].output
        assert malformed in str(list(app.query(ErrorMessage))[-1].render())
        assert "Context:" not in str(app.query_one(StatusBar).render())
        assert "Tokens:" not in str(app.query_one(StatusBar).render())


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/mode", "/approval"])
async def test_picker_commands_are_safe_from_composer_worker(tmp_path, command) -> None:
    app = CopperPilotApp(
        FakeRuntime(),
        LocalToolBroker(tmp_path),
        tmp_path,
        "thread",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = command
        area.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        app.screen.dismiss(None)
        await pilot.pause()


@pytest.mark.asyncio
async def test_cancel_during_active_turn_does_not_quit_or_crash(tmp_path) -> None:
    runtime = FakeRuntime()
    gate = asyncio.Event()

    async def blocked_stream(_values, _config):
        await gate.wait()
        if False:
            yield None

    runtime.astream = blocked_stream
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("long task")
        await _wait_until(
            pilot,
            lambda: (
                app._turn_task is not None and app._loading is not None and app._loading.is_mounted
            ),
        )
        await app.action_cancel_or_quit()
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert runtime.cancelled is True


@pytest.mark.asyncio
async def test_cancel_settles_active_tool_and_removes_loading(tmp_path) -> None:
    runtime = FakeRuntime()
    gate = asyncio.Event()

    async def tool_then_wait(_values, _config):
        yield (
            (),
            "custom",
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "read-1",
                    "tool_name": "read_file",
                    "arguments": {"file_path": "board.kicad_sch"},
                },
            },
        )
        await gate.wait()

    runtime.astream = tool_then_wait
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("long task")
        await _wait_until(
            pilot,
            lambda: (
                app._loading is not None
                and app._loading.is_mounted
                and "read-1" in app._tools
                and app._tools["read-1"].status == "running"
            ),
        )
        await app.action_cancel_or_quit()
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert app._tools["read-1"].status == "error"
        await _wait_until(pilot, lambda: not list(app.query(LoadingWidget)))


@pytest.mark.asyncio
async def test_cancel_still_cleans_up_when_transport_cancel_fails(tmp_path) -> None:
    class FailingCancelRuntime(FakeRuntime):
        async def acancel(self):
            self.cancelled = True
            raise OSError("socket already closed")

    runtime = FailingCancelRuntime()
    gate = asyncio.Event()

    async def blocked_stream(_values, _config):
        await gate.wait()
        if False:
            yield None

    runtime.astream = blocked_stream
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("long task")
        await _wait_until(
            pilot,
            lambda: (
                app._turn_task is not None and app._loading is not None and app._loading.is_mounted
            ),
        )
        await app.action_cancel_or_quit()
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert runtime.cancelled is True


@pytest.mark.asyncio
async def test_cancel_during_loading_mount_still_cleans_up(tmp_path) -> None:
    """Cancel while the spinner is still mounting must finish the turn."""
    runtime = FakeRuntime()
    release_mount = asyncio.Event()

    async def blocked_stream(_values, _config):
        await asyncio.Event().wait()
        if False:
            yield None

    runtime.astream = blocked_stream
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    original_mount = CopperPilotApp._mount

    async def hold_loading_mount(self, widget):
        await original_mount(self, widget)
        if isinstance(widget, LoadingWidget):
            await release_mount.wait()

    async with app.run_test(size=(100, 30)) as pilot:
        with patch.object(CopperPilotApp, "_mount", hold_loading_mount):
            await app._submit("long task")
            await _wait_until(
                pilot,
                lambda: app._loading is not None and app._loading.is_mounted,
            )
            await app.action_cancel_or_quit()
            await _wait_until(pilot, lambda: app._turn_task is None)
        assert app._turn_state.phase is TurnPhase.CANCELLED
        assert not list(app.query(LoadingWidget))
        assert not app.query_one(ChatInput).has_class("-busy")


@pytest.mark.asyncio
async def test_hosted_error_event_is_rendered_only_once(tmp_path) -> None:
    runtime = FakeRuntime()

    async def failing_stream(_values, _config):
        yield (), "custom", {"type": "copper.error", "data": "hosted failure"}
        raise RuntimeError("hosted failure")

    runtime.astream = failing_stream
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("fail")
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert len(list(app.query(ErrorMessage))) == 1


@pytest.mark.asyncio
async def test_failed_final_is_visible(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.final",
                "data": {"success": False, "error": "final failure"},
            }
        )
        await pilot.pause()
        assert "final failure" in str(list(app.query(ErrorMessage))[-1].render())


@pytest.mark.asyncio
async def test_malformed_checkpoint_state_does_not_abort_hydration(tmp_path) -> None:
    runtime = FakeRuntime()

    async def malformed_state(_config):
        return SimpleNamespace(
            values={
                "messages": "not-a-list",
                "copper_mode": "obsolete-mode",
                "copper_events": [
                    None,
                    {
                        "type": "copper.tool_request",
                        "data": {"tool_call_id": "bad", "arguments": "not-a-dict"},
                    },
                ],
            }
        )

    runtime.aget_state = malformed_state
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        assert app.copper_mode is CopperMode.AGENT
        assert list(app.query(ToolCallMessage)) == []


@pytest.mark.asyncio
async def test_hydration_preserves_canonical_message_and_tool_order(tmp_path) -> None:
    runtime = FakeRuntime()

    async def ordered_state(_config):
        return SimpleNamespace(
            values={
                "messages": [
                    HumanMessage(content="Review"),
                    AIMessage(
                        content="Before tool",
                        tool_calls=[
                            {
                                "id": "read-1",
                                "name": "read_file",
                                "args": {"file_path": "board.kicad_sch"},
                            }
                        ],
                    ),
                    ToolMessage(content="file contents", tool_call_id="read-1"),
                    AIMessage(content="After tool"),
                ],
                "copper_events": [],
            }
        )

    runtime.aget_state = ordered_state
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        children = list(app.query_one("#transcript", VerticalScroll).children)
        assert [type(child).__name__ for child in children] == [
            "WelcomeBanner",
            "UserMessage",
            "AssistantMessage",
            "WorkRunGroup",
            "AssistantMessage",
        ]
        assert list(children[3].query(ToolCallMessage))[0].output == "file contents"
        assert str(children[3].query_one(".work-run-header", Static).render()) == "Worked"


@pytest.mark.asyncio
async def test_stream_widgets_bound_accumulated_content(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event({"type": "copper.text", "data": "x" * (MAX_WIDGET_TEXT + 1_000)})
        await app._custom_event(
            {"type": "copper.reasoning", "data": "y" * (MAX_WIDGET_TEXT + 1_000)}
        )
        await pilot.pause()
        assistant = list(app.query(AssistantMessage))[-1]
        reasoning = list(app.query(ReasoningMessage))[-1]
        assert len(assistant.content) < MAX_WIDGET_TEXT + 100
        assert len(reasoning.content) < MAX_WIDGET_TEXT + 100
        assert assistant.content.endswith("[display truncated]")


@pytest.mark.asyncio
async def test_reasoning_collapses_at_tool_boundary_and_duplicate_sequence_is_ignored(
    tmp_path,
) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {"type": "copper.reasoning", "data": "first", "turn_id": "t", "sequence": 1}
        )
        await app._custom_event(
            {"type": "copper.reasoning", "data": "duplicate", "turn_id": "t", "sequence": 1}
        )
        reasoning = list(app.query(ReasoningMessage))[-1]
        assert reasoning.content == "first"
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "turn_id": "t",
                "sequence": 2,
                "data": {
                    "tool_call_id": "read-1",
                    "tool_name": "read_file",
                    "arguments": {"file_path": "board.kicad_sch"},
                },
            }
        )
        await pilot.pause()
        assert reasoning.collapsed is True


@pytest.mark.asyncio
async def test_resume_updates_checkpoint_and_hosted_conversation_identity(tmp_path) -> None:
    runtime = FakeRuntime()
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "old-thread")

    async def select_thread(_screen):
        return "resumed-thread"

    app._wait_for_modal = select_thread
    async with app.run_test(size=(100, 30)) as pilot:
        await app.action_resume_thread()
        await pilot.pause()
        assert app.thread_id == "resumed-thread"
        assert runtime.agent.conversation_id == "resumed-thread"


@pytest.mark.asyncio
async def test_hosted_ask_user_modal_round_trip(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        answer_task = asyncio.create_task(
            app.request_question({"question": "Which rail [/VCC_5V]?"})
        )
        await pilot.pause()
        assert isinstance(app.screen, QuestionScreen)
        answer = app.screen.query_one(Input)
        assert answer.has_focus
        await pilot.press("c", "o", "p", "p", "e", "r")
        await pilot.press("enter")
        assert await answer_task == {
            "status": "answered",
            "answer": "copper",
            "source": "custom",
        }


@pytest.mark.asyncio
async def test_hosted_ask_user_options_and_skip_are_structured(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        answer_task = asyncio.create_task(
            app.request_question(
                {"question": "Which connector?", "options": [" USB-C ", "", "Micro USB"]}
            )
        )
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        options = app.screen.query_one(OptionList)
        await _wait_until(pilot, lambda: options.has_focus)
        assert options.highlighted == 0
        await pilot.press("down", "enter")
        assert await answer_task == {
            "status": "answered",
            "answer": "Micro USB",
            "source": "option",
        }

        custom_task = asyncio.create_task(
            app.request_question({"question": "Other connector?", "options": ["USB-C", "Micro"]})
        )
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        await pilot.press("down", "down", "enter")
        await pilot.pause()
        assert isinstance(app.screen, QuestionScreen)
        custom = app.screen.query_one("#answer", Input)
        await _wait_until(pilot, lambda: custom.has_focus)
        await pilot.press("b", "a", "r", "r", "e", "l", "enter")
        assert await custom_task == {
            "status": "answered",
            "answer": "barrel",
            "source": "custom",
        }

        skip_task = asyncio.create_task(
            app.request_question({"question": "Continue?", "options": ["Yes", "No"]})
        )
        await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        options = app.screen.query_one(OptionList)
        await _wait_until(pilot, lambda: options.has_focus)
        await pilot.press("down", "down", "down", "enter")
        assert await skip_task == {"status": "skipped"}


@pytest.mark.asyncio
async def test_tool_approval_uses_dcode_style_preview_and_resumes_row(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    request = ApprovalRequest(
        tool_call_id="write-1",
        tool_name="write",
        canonical_name="write_file",
        arguments={"file_path": "notes.txt", "content": "copper"},
        reason="Local side effect",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "write-1",
                    "tool_name": "write",
                    "arguments": request.arguments,
                },
            }
        )
        decision = asyncio.create_task(app.request_approval(request))
        await _wait_until(
            pilot,
            lambda: any(menu.has_focus for menu in app.query(ApprovalMenu)),
        )
        menu = app.query_one(ApprovalMenu)
        assert "copper" in str(menu.query_one(".approval-preview Static").render())
        assert menu._selected == 0
        await pilot.press("down")
        assert menu._selected == 1
        await pilot.press("up", "enter")
        assert await decision is True
        assert app._tools["write-1"].status == "running"


@pytest.mark.asyncio
async def test_inline_approval_tab_collects_rejection_feedback(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    request = ApprovalRequest(
        tool_call_id="delete-1",
        tool_name="delete_file",
        canonical_name="delete",
        arguments={"file_path": "notes.txt"},
        reason="Local side effect",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "delete-1",
                    "tool_name": "delete_file",
                    "arguments": request.arguments,
                },
            }
        )
        decision = asyncio.create_task(app.request_approval(request))
        await _wait_until(
            pilot,
            lambda: any(menu.has_focus for menu in app.query(ApprovalMenu)),
        )
        await pilot.press("tab")
        reason = app.query_one(ApprovalMenu).query_one(Input)
        assert reason.display is True
        await pilot.press("k", "e", "e", "p", "space", "i", "t", "enter")
        assert await decision is False
        assert app._tools["delete-1"].output == "keep it"


@pytest.mark.asyncio
async def test_outside_workspace_approval_shows_reason_and_drops_auto(tmp_path) -> None:
    broker = LocalToolBroker(tmp_path)
    app = CopperPilotApp(FakeRuntime(), broker, tmp_path, "thread")
    request = ApprovalRequest(
        tool_call_id="shell-1",
        tool_name="bash",
        canonical_name="execute",
        arguments={"command": "find / -name kicad-cli"},
        reason="Outside the workspace: `find` searches /",
        outside_workspace="`find` searches /",
    )
    async with app.run_test(size=(100, 30)) as pilot:
        broker.mode = ApprovalMode.YOLO  # set after startup skips the YOLO notice
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "shell-1",
                    "tool_name": "bash",
                    "arguments": request.arguments,
                },
            }
        )
        decision = asyncio.create_task(app.request_approval(request))
        await _wait_until(
            pilot,
            lambda: any(menu.has_focus for menu in app.query(ApprovalMenu)),
        )
        menu = app.query_one(ApprovalMenu)
        scope = str(menu.query_one(".approval-scope", Static).render())
        assert "Outside the workspace: `find` searches /" in scope
        assert [kind for _label, kind in menu._options] == ["approve", "reject"]
        await pilot.press("a")  # no Auto shortcut for this prompt
        assert not decision.done()
        await pilot.press("n")
        assert await decision is False
        assert broker.mode is ApprovalMode.YOLO


@pytest.mark.asyncio
async def test_cancelling_auto_notice_keeps_current_approval_pending(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(copper_app_module, "auto_notice_acknowledged", lambda: False)
    monkeypatch.setattr(copper_app_module, "save_approval_mode", lambda _mode: None)
    request = ApprovalRequest(
        tool_call_id="write-1",
        tool_name="write",
        canonical_name="write_file",
        arguments={"file_path": "notes.txt", "content": "copper"},
        reason="Local side effect",
    )
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "write-1",
                    "tool_name": "write",
                    "arguments": request.arguments,
                },
            }
        )
        decision = asyncio.create_task(app.request_approval(request))
        await _wait_until(
            pilot,
            lambda: any(menu.has_focus for menu in app.query(ApprovalMenu)),
        )
        await pilot.press("a")
        await _wait_until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
        options = app.screen.query_one(OptionList)
        assert options.has_focus
        await pilot.press("enter")
        await _wait_until(
            pilot,
            lambda: any(menu.has_focus for menu in app.query(ApprovalMenu)),
        )
        assert decision.done() is False
        await pilot.press("y")
        assert await decision is True
        assert app.broker.mode is ApprovalMode.MANUAL


@pytest.mark.asyncio
async def test_successful_tools_fold_into_one_expandable_summary(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        for tool_id, name in (("shell-1", "bash"), ("read-1", "read_file")):
            await app._custom_event(
                {
                    "type": "copper.tool_request",
                    "data": {
                        "tool_call_id": tool_id,
                        "tool_name": name,
                        "arguments": (
                            {"command": "printf ok"}
                            if name == "bash"
                            else {"file_path": "board.kicad_sch"}
                        ),
                    },
                }
            )
            await app._custom_event(
                {
                    "type": "copper.tool_result",
                    "data": {"tool_call_id": tool_id, "result": {"result": "ok"}},
                }
            )
        await app._custom_event({"type": "copper.text", "data": "Done"})
        await pilot.pause()

        group = list(app.query(ToolGroupSummary))[-1]
        summary = str(group.query_one(".tool-group-summary").render())
        assert "Ran 1 shell command" in summary
        assert "Read 1 file" in summary
        assert group.expanded is False
        assert all(tool.display is False for tool in group.tools)
        group.toggle()
        assert group.expanded is True
        assert all(tool.display is True for tool in group.tools)


@pytest.mark.asyncio
async def test_failed_shell_stays_visible_and_is_not_reported_as_success(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "shell-1",
                    "tool_name": "bash",
                    "arguments": {"command": "python -c 'bad'"},
                },
            }
        )
        await app._custom_event(
            {
                "type": "copper.tool_result",
                "data": {
                    "tool_call_id": "shell-1",
                    "result": {"result": "SyntaxError\nExit code: 1", "exit_code": 1},
                },
            }
        )
        await pilot.pause()

        tool = app._tools["shell-1"]
        assert tool.status == "error"
        assert tool.display is True


@pytest.mark.asyncio
async def test_rejected_tool_result_remains_rejected(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "delete-1",
                    "tool_name": "delete_file",
                    "arguments": {"file_path": "notes.txt"},
                },
            }
        )
        app._tools["delete-1"].set_rejected("Keep this file")
        await app._custom_event(
            {
                "type": "copper.tool_result",
                "data": {
                    "tool_call_id": "delete-1",
                    "result": {"error": "ToolRejected: rejected", "rejected": True},
                },
            }
        )
        await pilot.pause()
        assert app._tools["delete-1"].status == "rejected"
        assert "rejected" not in app._tools["delete-1"].output.lower()
        assert app._tools["delete-1"].output == "Keep this file"


def test_work_duration_matches_desktop_contract() -> None:
    assert format_work_duration(4.2) == "4s"
    assert format_work_duration(60) == "1 min"
    assert format_work_duration(125) == "2 mins 5s"
    assert format_work_duration(3_660) == "1 hr 1 min"


@pytest.mark.asyncio
async def test_uninterrupted_reasoning_and_tools_become_one_work_run(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        for index in range(4):
            await app._custom_event({"type": "copper.reasoning", "data": f"step {index}"})
            await app._custom_event(
                {
                    "type": "copper.tool_request",
                    "data": {
                        "tool_call_id": f"shell-{index}",
                        "tool_name": "bash",
                        "arguments": {"command": f"printf {index}"},
                    },
                }
            )
            await app._custom_event(
                {
                    "type": "copper.tool_result",
                    "data": {
                        "tool_call_id": f"shell-{index}",
                        "result": {"result": str(index)},
                    },
                }
            )
        await pilot.pause()

        work_runs = list(app.query(WorkRunGroup))
        assert len(work_runs) == 1
        work_run = work_runs[0]
        assert str(work_run.query_one(".work-run-header", Static).render()).startswith(
            "Worked for "
        )
        assert sum(unit.display for unit in work_run.units) == 3
        assert len(list(app.query(ToolGroupSummary))) == 1

        await app._custom_event({"type": "copper.text", "data": "Done"})
        await pilot.pause()
        assert work_run.has_class("-complete")
        assert work_run.query_one(".work-run-body").display is False


@pytest.mark.asyncio
async def test_failed_work_remains_visible_after_work_run_finishes(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._custom_event(
            {
                "type": "copper.tool_request",
                "data": {
                    "tool_call_id": "shell-failed",
                    "tool_name": "bash",
                    "arguments": {"command": "false"},
                },
            }
        )
        await app._custom_event(
            {
                "type": "copper.tool_result",
                "data": {
                    "tool_call_id": "shell-failed",
                    "result": {"result": "failed", "exit_code": 1},
                },
            }
        )
        await app._custom_event({"type": "copper.text", "data": "Could not finish"})
        await pilot.pause()

        work_run = list(app.query(WorkRunGroup))[-1]
        assert work_run.has_class("-failed")
        assert work_run.query_one(".work-run-body").display is True
        assert app._tools["shell-failed"].display is True


@pytest.mark.asyncio
async def test_slash_completion_uses_dcode_keyboard_contract(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    submitted: list[str] = []

    async def capture(value: str) -> None:
        submitted.append(value)

    app._handle_submission = capture
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "/"
        area.focus()
        await pilot.pause()
        options = app.query_one("#completions", OptionList)
        await pilot.press("down")
        await pilot.pause()
        assert options.highlighted == 1
        expected = app.query_one(ChatInput)._matches[1].name

        await pilot.press("enter")
        await pilot.pause()
        assert submitted == [expected]
        assert area.text == ""

        area.text = "/"
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.query_one(ChatInput).completion_active is False


@pytest.mark.asyncio
async def test_file_completion_applies_without_submitting(tmp_path) -> None:
    (tmp_path / "alpha.txt").write_text("a", encoding="utf-8")
    (tmp_path / "beta.txt").write_text("b", encoding="utf-8")
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    submitted: list[str] = []

    async def capture(value: str) -> None:
        submitted.append(value)

    app._handle_submission = capture
    async with app.run_test(size=(100, 30)) as pilot:
        area = app.query_one(TextArea)
        area.text = "@"
        area.focus()
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
        assert area.text in {"@alpha.txt ", "@beta.txt "}
        assert submitted == []


@pytest.mark.asyncio
async def test_completion_wrap_space_tab_and_history_boundaries(tmp_path) -> None:
    (tmp_path / "alpha.txt").write_text("a", encoding="utf-8")
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        composer = app.query_one(ChatInput)
        area = app.query_one(TextArea)
        area.text = "/"
        area.focus()
        await pilot.pause()
        await pilot.press("up")
        await pilot.pause()
        assert composer._selected_index == len(composer._matches) - 1
        expected = composer._matches[-1].name
        await pilot.press("tab")
        await pilot.pause()
        assert area.text == f"{expected} "

        area.text = "/he"
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
        assert area.text == "/help "

        area.text = "@alpha"
        area.move_cursor((0, len(area.text)))
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
        assert area.text == "@alpha "

        history_area = app.query_one(ComposerTextArea)
        history_area.input_history = ["older prompt"]
        history_area.history_index = 1
        history_area.text = "line one\nline two"
        history_area.move_cursor((1, 4))
        await pilot.press("up")
        await pilot.pause()
        assert history_area.text == "line one\nline two"
        history_area.move_cursor((0, 0))
        await pilot.press("up")
        await pilot.pause()
        assert history_area.text == "older prompt"


@pytest.mark.asyncio
async def test_cancelling_modal_wait_dismisses_prompt(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        answer_task = asyncio.create_task(app.request_question({"question": "Continue?"}))
        await pilot.pause()
        assert isinstance(app.screen, QuestionScreen)
        answer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await answer_task
        await pilot.pause()
        assert not isinstance(app.screen, QuestionScreen)


@pytest.mark.asyncio
async def test_retry_event_updates_status_and_error_event_fails_the_turn(tmp_path) -> None:
    runtime = FakeRuntime()

    async def retrying_stream(_values, _config):
        yield (
            (),
            "custom",
            {
                "type": "copper.retry",
                "data": {"stage": "scheduled", "attempt": 2, "will_retry": True},
                "title": "Retrying (1/2) in 5s: close code 1011",
            },
        )
        yield (), "custom", {"type": "copper.error", "data": "gave up"}

    runtime.astream = retrying_stream
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("fail")
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert app._turn_state.phase is TurnPhase.FAILED
        assert len(list(app.query(ErrorMessage))) == 1


def _blocked_runtime() -> tuple[FakeRuntime, asyncio.Event]:
    runtime = FakeRuntime()
    gate = asyncio.Event()

    async def blocked_stream(_values, _config):
        await gate.wait()
        if False:
            yield None

    runtime.astream = blocked_stream
    return runtime, gate


def _side_runner(calls: list, gate: asyncio.Event | None = None):
    async def runner(credential, request):
        calls.append(request)
        if gate is not None:
            await gate.wait()
        question = request.query.rsplit("Question: ", 1)[-1]
        return f"answer to {question}"

    return runner


@pytest.mark.asyncio
async def test_btw_answers_without_touching_the_running_turn(tmp_path) -> None:
    runtime, gate = _blocked_runtime()
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    calls: list = []
    app._btw_runner = _side_runner(calls)
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("long task")
        await _wait_until(pilot, lambda: app._loading is not None and app._loading.is_mounted)
        turn = app._turn_task
        area = app.query_one(TextArea)
        area.text = "/btw what is it doing?"
        area.focus()
        await pilot.press("enter")
        panel = app.query_one(copper_widgets_module.BtwPanel)
        await _wait_until(pilot, lambda: app._btw.current() is not None)
        await _wait_until(pilot, lambda: app._btw.current().status == "done")
        assert panel.is_open and panel.has_focus
        assert app._btw.current().answer == "answer to what is it doing?"
        request = calls[0]
        assert request.mode is CopperMode.ASK
        assert request.conversation_id != "thread"
        assert any("long task" in message.content for message in request.context)
        assert len(app.query(UserMessage)) == 1
        assert not app.query(AssistantMessage)
        assert "answer to" not in app._last_assistant_content
        assert app._turn_task is turn and not turn.done()

        await pilot.press("escape")
        await pilot.pause()
        assert not panel.is_open
        assert runtime.cancelled is False
        assert app._turn_task is turn and not turn.done()
        assert app.query_one(TextArea).has_focus

        await pilot.press("escape")
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert runtime.cancelled is True
        gate.set()


@pytest.mark.asyncio
async def test_btw_esc_in_composer_closes_panel_first(tmp_path) -> None:
    runtime, gate = _blocked_runtime()
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("long task")
        await _wait_until(pilot, lambda: app._turn_task is not None)
        await app._btw_command("")
        panel = app.query_one(copper_widgets_module.BtwPanel)
        assert panel.is_open
        app.query_one(TextArea).focus()
        await pilot.press("escape")
        await pilot.pause()
        assert not panel.is_open
        assert runtime.cancelled is False
        gate.set()


@pytest.mark.asyncio
async def test_btw_navigation_copy_and_clear(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    app._btw_runner = _side_runner([])
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("first?")
        await app._btw_command("second?")
        await _wait_until(pilot, lambda: app._btw.pending() == 0)
        panel = app.query_one(copper_widgets_module.BtwPanel)
        assert panel.has_focus and (panel.position, panel.total) == (2, 2)
        await pilot.press("left")
        assert app._btw.current().question == "first?"
        assert panel.position == 1
        await pilot.press("left")
        assert app._btw.current().question == "first?"
        await pilot.press("right_square_bracket")
        assert app._btw.current().question == "second?"
        await pilot.press("shift+left")
        assert app._btw.current().question == "first?"
        with patch.object(copper_app_module.pyperclip, "copy") as copy:
            await pilot.press("c")
        copy.assert_called_once_with("answer to first?")
        await pilot.press("x")
        assert len(app._btw) == 0
        assert panel.is_open


@pytest.mark.asyncio
async def test_btw_type_through_returns_to_prompt(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("")
        await pilot.pause()
        panel = app.query_one(copper_widgets_module.BtwPanel)
        assert panel.has_focus
        await pilot.press("h")
        area = app.query_one(TextArea)
        assert area.has_focus and area.text == "h"
        assert panel.is_open


@pytest.mark.asyncio
async def test_btw_is_not_shadowed_by_a_skill_and_shows_local_status(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    calls: list = []
    app._btw_runner = _side_runner(calls)
    async with app.run_test(size=(100, 30)) as pilot:
        app._skills["btw"] = SimpleNamespace(id="btw", label="Btw")
        await app._handle_submission("/btw")
        await pilot.pause()
        panel = app.query_one(copper_widgets_module.BtwPanel)
        assert panel.is_open and panel.total == 0
        assert "No turn is running" in panel.query_one(".btw-answer").source
        assert not app.query(UserMessage)
        assert app._selected_skill is None
        assert calls == []


@pytest.mark.asyncio
async def test_btw_caps_in_flight_and_clear_cancels(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    gate = asyncio.Event()
    calls: list = []
    app._btw_runner = _side_runner(calls, gate)
    async with app.run_test(size=(100, 30)) as pilot:
        for index in range(4):
            await app._btw_command(f"q{index}?")
        assert len(app._btw) == 3
        await _wait_until(pilot, lambda: len(calls) == 3)
        tasks = set(app._btw_tasks)
        await app._command("/clear")
        await pilot.pause()
        assert len(app._btw) == 0
        assert not app.query_one(copper_widgets_module.BtwPanel).is_open
        assert all(task.cancelled() or task.done() for task in tasks)


@pytest.mark.asyncio
async def test_btw_answer_while_closed_only_notifies(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    gate = asyncio.Event()
    app._btw_runner = _side_runner([], gate)
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("later?")
        panel = app.query_one(copper_widgets_module.BtwPanel)
        await pilot.press("escape")
        assert not panel.is_open
        with patch.object(app, "notify") as notify:
            gate.set()
            await _wait_until(pilot, lambda: app._btw.pending() == 0)
        notify.assert_called_once_with("Side question finished. Type /btw to view.", markup=False)
        assert not panel.is_open
        assert app.query_one(TextArea).has_focus


@pytest.mark.asyncio
async def test_btw_error_stays_in_panel(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("are we logged in?")
        await _wait_until(pilot, lambda: app._btw.pending() == 0)
        entry = app._btw.current()
        assert entry.status == "error" and "Not authenticated" in entry.answer
        assert not app.query(ErrorMessage)


@pytest.mark.asyncio
async def test_btw_panel_skips_rendering_an_unchanged_answer(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    app._btw_runner = _side_runner([])
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("first?")
        await app._btw_command("second?")
        await _wait_until(pilot, lambda: app._btw.pending() == 0)
        await pilot.pause()
        panel = app.query_one(copper_widgets_module.BtwPanel)
        answer = panel.query_one(".btw-answer", copper_widgets_module.Markdown)
        with patch.object(answer, "update", wraps=answer.update) as update:
            await pilot.press("left")
            await pilot.press("left")
            await pilot.press("shift+left")
            assert update.call_count == 1
            await app._btw_command("")
            assert update.call_count == 2
            await pilot.press("right")
            await pilot.press("right")
            await app._btw_command("")
            assert update.call_count == 2


def test_btw_panel_markdown_shortens_long_answers() -> None:
    shorten = copper_widgets_module.btw_panel_markdown
    limit = copper_widgets_module.BTW_PANEL_LINES
    assert shorten("short answer") == "short answer"
    long_list = "\n".join(f"- item {index}" for index in range(limit * 3))
    shortened = shorten(long_list)
    assert f"- item {limit - 1}" in shortened and f"- item {limit}\n" not in shortened
    assert shortened.endswith("Press c to copy the full answer._")
    fenced = "```text\n" + "\n".join(f"line {index}" for index in range(limit * 2)) + "\n```"
    assert shorten(fenced).count("```") == 2
    tilde = "~~~text\n" + "\n".join(f"line {index}" for index in range(limit * 2))
    assert shorten(tilde).count("~~~") == 2
    huge_line = "x" * (copper_widgets_module.BTW_PANEL_CHARS * 2)
    assert len(shorten(huge_line)) < copper_widgets_module.BTW_PANEL_CHARS + 100


@pytest.mark.asyncio
async def test_btw_panel_renders_a_short_view_but_copies_everything(tmp_path) -> None:
    long_answer = "\n".join(f"- point {index}" for index in range(500))

    async def runner(_credential, _request):
        return long_answer

    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    app._btw_runner = runner
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("everything?")
        await _wait_until(pilot, lambda: app._btw.pending() == 0)
        await pilot.pause()
        panel = app.query_one(copper_widgets_module.BtwPanel)
        source = panel.query_one(".btw-answer", copper_widgets_module.Markdown).source
        assert "- point 499" not in source and "Press c to copy" in source
        with patch.object(copper_app_module.pyperclip, "copy") as copy:
            await pilot.press("c")
        copy.assert_called_once_with(long_answer)


@pytest.mark.asyncio
async def test_clear_forgets_the_request_shown_by_btw(tmp_path) -> None:
    runtime, gate = _blocked_runtime()
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("long task")
        await _wait_until(pilot, lambda: app._loading is not None and app._loading.is_mounted)
        gate.set()
        await _wait_until(pilot, lambda: app._turn_task is None)
        await app._command("/clear")
        await app._btw_command("")
        source = app.query_one(copper_widgets_module.BtwPanel).query_one(".btw-answer").source
        assert "long task" not in source


@pytest.mark.asyncio
async def test_btw_cancels_a_question_dropped_from_history(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    gate = asyncio.Event()
    app._btw.limit = 1
    app._btw_runner = _side_runner([], gate)
    async with app.run_test(size=(100, 30)) as pilot:
        await app._btw_command("old?")
        await _wait_until(pilot, lambda: len(app._btw_tasks) == 1)
        dropped = next(iter(app._btw_tasks))
        await app._btw_command("new?")
        await _wait_until(pilot, lambda: dropped.cancelled())
        assert [entry.question for entry in app._btw.entries] == ["new?"]
        gate.set()
        await _wait_until(pilot, lambda: app._btw.pending() == 0)


# ------------------------------------------------------------- turn resume


class ResumableRuntime(FakeRuntime):
    """A thread with an unfinished turn; resuming it clears the journal."""

    def __init__(self) -> None:
        super().__init__()
        from copper_pilot_cli.turn_journal import TurnJournal

        self.journal: object | None = TurnJournal(
            query="Route the USB pair", original_len=1, last_error={"type": "connection"}
        )
        self.values: list[dict] = []

    async def unfinished_turn(self, _config):
        return self.journal

    async def astream(self, values, _config):
        self.values.append(values)
        self.journal = None
        yield (), "custom", {"type": "copper.text", "data": "routed"}
        yield (), "custom", {"type": "copper.final", "data": {"success": True}}


@pytest.mark.asyncio
async def test_unfinished_turn_is_offered_and_resumed_with_slash_resume(tmp_path) -> None:
    from copper_pilot_cli.copper_widgets import ResumeNotice

    runtime = ResumableRuntime()
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await _wait_until(pilot, lambda: bool(list(app.query(ResumeNotice))))
        notice = str(list(app.query(ResumeNotice))[0].render())
        assert "Route the USB pair" in notice and "/resume" in notice
        await app._command("/resume")
        await _wait_until(pilot, lambda: app._turn_task is None and runtime.values)
        assert runtime.values == [{"copper_resume": {}}]
        assert not list(app.query(ResumeNotice))
        assert app._turn_state.phase is TurnPhase.COMPLETED


@pytest.mark.asyncio
async def test_exhausted_turn_shows_the_resume_affordance(tmp_path) -> None:
    from copper_pilot_cli.copper_widgets import ResumeNotice

    runtime = FakeRuntime()

    async def exhausted(_values, _config):
        yield (
            (),
            "custom",
            {
                "type": "copper.resume",
                "data": {"attempt": 9, "will_retry": False, "manual_resume": True},
                "title": "Turn unfinished",
            },
        )
        yield (), "custom", {"type": "copper.error", "data": {"message": "gave up"}}

    runtime.astream = exhausted
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("route it")
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert len(list(app.query(ResumeNotice))) == 1


@pytest.mark.asyncio
async def test_provider_capacity_waits_show_a_countdown_not_an_error(tmp_path) -> None:
    from copper_pilot_cli.copper_graph import PROVIDER_BUSY_PAUSED_MESSAGE
    from copper_pilot_cli.copper_widgets import ResumeNotice

    runtime = FakeRuntime()
    gate = asyncio.Event()
    seen: list[str] = []

    async def busy(_values, _config):
        wait = {"kind": "capacity_wait", "phase": "retrying", "retry_in_s": 20, "message": "m"}
        yield (), "custom", {"type": "copper.capacity_wait", "data": wait, "title": "t"}
        await gate.wait()
        gate.clear()
        yield (
            (),
            "custom",
            {
                "type": "copper.resume",
                "data": {"reason": "provider_busy", "will_retry": True, "delay_s": 45.0},
            },
        )
        await gate.wait()
        yield (
            (),
            "custom",
            {
                "type": "copper.resume",
                "data": {"reason": "provider_busy", "will_retry": False, "manual_resume": True},
            },
        )
        yield (
            (),
            "custom",
            {
                "type": "copper.error",
                "data": {"type": "provider_busy", "message": PROVIDER_BUSY_PAUSED_MESSAGE},
            },
        )

    runtime.astream = busy
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(100, 30)) as pilot:
        await app._submit("route it")

        def status() -> str:
            return app._loading.status_text if app._loading is not None else ""

        await _wait_until(pilot, lambda: "next try in" in status())
        seen.append(status())
        assert app._countdown is not None
        gate.set()
        await _wait_until(pilot, lambda: "continuing in" in status())
        seen.append(status())
        gate.set()
        await _wait_until(pilot, lambda: app._turn_task is None)
        assert app._countdown is None
        (notice,) = list(app.query(ResumeNotice))
        assert "high demand" in str(notice.render())
        assert not list(app.query(ErrorMessage))
    assert seen[0].startswith("High demand — waiting to continue (next try in ")
    assert seen[1].startswith("CopperPilot is under high demand; continuing in ")


# ------------------------------------------------------------ context protocol

CONTEXT_USAGE = {
    "model": "gemini-4-carbon",
    "context_tokens": 470_000,
    "context_limit": 1_048_576,
    "auto_compact_at": 812_972,
}


class ContextAgent(FakeAgent):
    credential = object()
    effort = CopperEffort.BALANCED
    conversation_id = "thread"

    def __init__(self) -> None:
        self.context = SimpleNamespace(schematic_path=None, pcb_path=None)
        self.requests: list[dict[str, Any]] = []
        self.counts: list[dict[str, Any]] = []

    async def acompact(self, payload):
        self.requests.append(payload)
        return {
            "compaction": {
                "id": "cmp_1",
                "summary": "## Session intent\nBoard",
                "pre_tokens": 182_000,
                "post_tokens": 31_000,
            },
            "keep_from_index": 2,
        }

    async def acount_context(self, payload):
        self.counts.append(payload)
        return {
            "estimated_tokens": 51_234,
            "context_limit": 1_048_576,
            "auto_compact_at": 812_972,
            "breakdown": {"system_and_tools": 23_000, "history": 26_000},
        }


class ContextRuntime(FakeRuntime):
    def __init__(self, values: dict[str, Any]) -> None:
        super().__init__()
        self.agent = ContextAgent()
        self.values = values
        self.updates: list[dict[str, Any]] = []

    async def aget_state(self, _config):
        return SimpleNamespace(values=self.values)

    async def aupdate_state(self, _config, values, *, as_node=None):
        assert as_node == "copper_pilot"
        self.updates.append(values)
        self.values = {**self.values, **{k: v for k, v in values.items() if k != "copper_events"}}

    async def unfinished_turn(self, _config):
        return None


def chat_values(**extra: Any) -> dict[str, Any]:
    return {
        "messages": [
            HumanMessage(content="Build a board", id="h1"),
            AIMessage(content="Planned it.", id="a1"),
            HumanMessage(content="Route it", id="h2"),
            AIMessage(content="Routed.", id="a2"),
        ],
        **extra,
    }


def test_status_line_shows_the_context_meter_when_it_fits() -> None:
    from copper_pilot_cli.copper_chrome import status_content
    from copper_pilot_cli.copper_theme import ColorMode

    line = status_content(
        120, chat_mode="agent", effort="balanced", mode=ColorMode.NONE, context="ctx 45% · 470K/1M"
    ).plain
    assert line.endswith("ctx 45% · 470K/1M  /help") and len(line) == 120
    narrow = status_content(
        60, chat_mode="agent", effort="balanced", mode=ColorMode.NONE, context="ctx 45% · 470K/1M"
    ).plain
    assert "ctx" not in narrow


@pytest.mark.asyncio
async def test_meter_follows_stored_and_live_context_usage(tmp_path) -> None:
    runtime = ContextRuntime(chat_values(copper_context_usage=CONTEXT_USAGE))
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        assert "ctx 45% · 470K/1M" in str(app.query_one(StatusBar).render())
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {"kind": "context_usage", **CONTEXT_USAGE, "context_tokens": 900_000},
            }
        )
        assert "ctx 86% · 900K/1M" in str(app.query_one(StatusBar).render())
        await app._custom_event(
            {
                "type": "copper.final",
                "data": {"success": True, "context_usage": {**CONTEXT_USAGE, "context_tokens": 1}},
            }
        )
        assert "ctx 0% · 1/1M" in str(app.query_one(StatusBar).render())
        await app._custom_event(
            {
                "type": "copper.status_event",
                "data": {
                    "kind": "context_compacted",
                    "compaction": {"pre_tokens": 9, "post_tokens": 1},
                },
            }
        )
        assert list(app.query(AssistantMessage))[-1].content == "*Context compacted · 9 → 1 tokens*"


@pytest.mark.asyncio
async def test_compact_command_stores_the_record_and_prints_a_notice(tmp_path) -> None:
    runtime = ContextRuntime(chat_values(copper_context_usage=CONTEXT_USAGE))
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await app._handle_submission("/compact the power tree")
        (request,) = runtime.agent.requests
        assert request["trigger"] == "manual" and request["instructions"] == "the power tree"
        (updates,) = runtime.updates
        assert updates["copper_compaction"]["last_message_id"] == "a1"
        assert (
            list(app.query(AssistantMessage))[-1].content
            == "*Context compacted · 182K → 31K tokens*"
        )
        assert "ctx 3% · 31K/1M" in str(app.query_one(StatusBar).render())
        assert app._turn_task is None

        await app._handle_submission("/context")
        text = list(app.query(AssistantMessage))[-1].content
        assert "- Context: 3% used · 31K / 1M tokens" in text
        assert "- Compacted: 182K → 31K tokens (manual)" in text
        assert "- Workspace:" in text
        assert runtime.agent.counts == []


@pytest.mark.asyncio
async def test_context_command_counts_without_a_measurement(tmp_path) -> None:
    runtime = ContextRuntime(chat_values())
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        assert "ctx" not in str(app.query_one(StatusBar).render())
        await app._handle_submission("/context")
        (count,) = runtime.agent.counts
        assert [item["role"] for item in count["context"]] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        text = list(app.query(AssistantMessage))[-1].content
        assert "- Context (estimated): 5% used · 51K / 1M tokens" in text
        assert "- Breakdown: system and tools 23K · history 26K" in text


@pytest.mark.asyncio
async def test_compact_command_needs_a_login(tmp_path) -> None:
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await app._handle_submission("/compact")
        assert "Log in" in str(list(app.query(ErrorMessage))[-1].render())


@pytest.mark.asyncio
async def test_compact_with_active_subagents_needs_a_second_compact(tmp_path) -> None:
    folder = tmp_path / ".copperpilot" / "scratch"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(
        '{"version": 2, "units": {"a": {"unit_id": "a", "status": "running"},'
        ' "b": {"unit_id": "b", "status": "queued"}}}',
        encoding="utf-8",
    )
    runtime = ContextRuntime(chat_values(copper_context_usage=CONTEXT_USAGE))
    app = CopperPilotApp(runtime, LocalToolBroker(tmp_path), tmp_path, "thread")
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await app._handle_submission("/compact")
        assert runtime.agent.requests == []
        assert list(app.query(AssistantMessage))[-1].content == (
            "*2 subagent workers are still queued/running/paused; compacting now drops "
            "context a resume needs. Run /compact again to compact anyway.*"
        )
        # A warning older than 60 s does not count as confirmation.
        app._compact_warned_at -= 61
        await app._handle_submission("/compact")
        assert runtime.agent.requests == []
        await app._handle_submission("/compact")
        assert len(runtime.agent.requests) == 1
        assert "Context compacted" in list(app.query(AssistantMessage))[-1].content


def _write_local_skill(tmp_path, skill_id: str = "review-board") -> None:
    folder = tmp_path / ".copperpilot" / "skills" / skill_id
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        """---
required_inputs: A KiCad project
artifact_outputs: Review notes
---
# Skill: Review Board

## Objective
Review the board for electrical risks.
"""
    )


def _skill_app(tmp_path, skill_id: str = "review-board") -> CopperPilotApp:
    _write_local_skill(tmp_path, skill_id)
    app = CopperPilotApp(FakeRuntime(), LocalToolBroker(tmp_path), tmp_path, "thread")
    app.runtime.agent.credential = object()
    return app


@pytest.mark.asyncio
async def test_skill_manifest_syncs_successfully_in_background(tmp_path) -> None:
    app = _skill_app(tmp_path)
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(return_value={"effective_manifest_id": "manifest-1"}),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
    assert app.runtime.agent.skill_manifest_id == "manifest-1"
    assert app._skill_manifest_error is None


@pytest.mark.asyncio
async def test_skill_invocation_waits_for_delayed_manifest_resolution(tmp_path) -> None:
    """Reproduces the race deterministically: no sleeps, gated on an Event."""
    app = _skill_app(tmp_path)
    released = asyncio.Event()
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture

    async def delayed_resolve(_credential, _skills, **_kwargs):
        await released.wait()
        return {"effective_manifest_id": "late-manifest"}

    with patch.object(copper_app_module, "resolve_skill_manifest", delayed_resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app._skill_manifest_state == "pending"
            task = asyncio.create_task(app._handle_submission("/review-board"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            # The manifest has not resolved yet, so the skill must not have fired.
            assert submitted == []
            assert app.runtime.agent.workflow is None
            released.set()
            await asyncio.wait_for(task, timeout=2)
    assert submitted
    assert app.runtime.agent.skill_manifest_id == "late-manifest"
    assert app.runtime.agent.workflow == "review-board"


@pytest.mark.asyncio
async def test_skill_manifest_sync_failure_is_reported(tmp_path) -> None:
    app = _skill_app(tmp_path)
    notifications: list[tuple[str, str | None]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs.get("severity")))
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(side_effect=RuntimeError("manifest endpoint boom")),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
    assert "manifest endpoint boom" in (app._skill_manifest_error or "")
    assert app.runtime.agent.skill_manifest_id is None
    assert any(severity == "error" for _message, severity in notifications)


@pytest.mark.asyncio
async def test_skill_request_is_refused_after_failed_sync(tmp_path) -> None:
    app = _skill_app(tmp_path)
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
            await app._handle_submission("/review-board")
    # No skill-manifest id was ever registered, so the request must not be sent.
    assert submitted == []
    assert app.runtime.agent.workflow is None
    assert app.runtime.agent.skill_manifest_id is None


@pytest.mark.asyncio
async def test_retry_after_failed_skill_sync_recovers(tmp_path) -> None:
    app = _skill_app(tmp_path)
    attempts = {"count": 0}

    async def flaky_resolve(_credential, _skills, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("boom")
        return {"effective_manifest_id": "manifest-2"}

    with patch.object(copper_app_module, "resolve_skill_manifest", flaky_resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
            await app._command("/skills retry")
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
    assert attempts["count"] == 2
    assert app.runtime.agent.skill_manifest_id == "manifest-2"


@pytest.mark.asyncio
async def test_ordinary_chat_works_while_skill_manifest_service_is_unavailable(
    tmp_path,
) -> None:
    app = _skill_app(tmp_path)
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(side_effect=RuntimeError("manifest service down")),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            # Ordinary chat must not be blocked by a pending or failed skill sync.
            await app._handle_submission("hello there")
    assert submitted == ["hello there"]


@pytest.mark.asyncio
async def test_skill_sync_cancellation_is_not_reported_as_a_failure(tmp_path) -> None:
    app = _skill_app(tmp_path)
    started = asyncio.Event()
    hang = asyncio.Event()

    async def hangs_forever(_credential, _skills, **_kwargs):
        started.set()
        await hang.wait()  # never resolves on its own

    with patch.object(copper_app_module, "resolve_skill_manifest", hangs_forever):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(started.wait(), timeout=2)
            assert app._skill_manifest_state == "pending"
            task = app._skill_resolve_worker
            task.cancel()
            with pytest.raises((asyncio.CancelledError, Exception)):
                await task.wait()
            await pilot.pause()
            # Cancellation must stay distinct from an ordinary sync failure,
            # and must not leave the state "pending" forever with no worker.
            assert app._skill_manifest_state == "idle"
            assert app._skill_manifest_error is None


@pytest.mark.asyncio
async def test_retry_immediately_after_cancellation_recovers(tmp_path) -> None:
    app = _skill_app(tmp_path)
    started = asyncio.Event()
    hang = asyncio.Event()

    async def hangs_then_retry(_credential, _skills, **_kwargs):
        if not started.is_set():
            started.set()
            await hang.wait()
        return {"effective_manifest_id": "manifest-after-retry"}

    with patch.object(copper_app_module, "resolve_skill_manifest", hangs_then_retry):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(started.wait(), timeout=2)
            app._skill_resolve_worker.cancel()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "idle")
            await app._command("/skills retry")
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
    assert app.runtime.agent.skill_manifest_id == "manifest-after-retry"


@pytest.mark.asyncio
async def test_cancellation_of_replaced_worker_does_not_clobber_newer_sync(
    tmp_path,
) -> None:
    """Workspace A's cancelled, stale worker must never reset workspace B's state."""
    app = _skill_app(tmp_path)
    first_started = asyncio.Event()
    first_hang = asyncio.Event()
    calls = {"count": 0}

    async def resolve(_credential, _skills, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            first_started.set()
            await first_hang.wait()
            return {"effective_manifest_id": "stale-a"}
        return {"effective_manifest_id": "fresh-b"}

    with patch.object(copper_app_module, "resolve_skill_manifest", resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(first_started.wait(), timeout=2)
            stale_worker = app._skill_resolve_worker
            # Simulate switching workspaces: a brand new sync starts, which
            # textual's exclusive worker group cancels the old one for.
            app._load_skills()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
            assert app.runtime.agent.skill_manifest_id == "fresh-b"
            # Let workspace A's cancelled worker actually finish unwinding.
            first_hang.set()
            with contextlib.suppress(Exception):
                await stale_worker.wait()
            await pilot.pause()
    # Workspace A's late result must not have overwritten workspace B's.
    assert app._skill_manifest_state == "ready"
    assert app.runtime.agent.skill_manifest_id == "fresh-b"


@pytest.mark.asyncio
async def test_skill_invocation_follows_replacement_worker(tmp_path) -> None:
    """A skill invocation waiting on a worker that gets replaced (e.g. a
    workspace switch) must follow the replacement instead of aborting."""
    app = _skill_app(tmp_path)
    first_started = asyncio.Event()
    first_hang = asyncio.Event()
    calls = {"count": 0}
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    async def resolve(_credential, _skills, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            first_started.set()
            await first_hang.wait()
            return {"effective_manifest_id": "stale-a"}
        return {"effective_manifest_id": "fresh-b"}

    app._submit = capture
    with patch.object(copper_app_module, "resolve_skill_manifest", resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(first_started.wait(), timeout=2)
            task = asyncio.create_task(app._handle_submission("/review-board"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert submitted == []
            # Replace worker A with worker B (textual's exclusive worker
            # group cancels A); the waiting invocation must pick up B.
            app._load_skills()
            await asyncio.wait_for(task, timeout=2)
            await pilot.pause()
    assert submitted == ["Apply the Review Board skill."]
    assert app.runtime.agent.workflow == "review-board"
    assert app.runtime.agent.skill_manifest_id == "fresh-b"


@pytest.mark.asyncio
async def test_replaced_worker_cancellation_does_not_emit_user_cancelled_notice(
    tmp_path,
) -> None:
    """The replaced worker's cancellation must never be reported as if the
    user had cancelled the invocation by submitting another message."""
    app = _skill_app(tmp_path)
    first_started = asyncio.Event()
    first_hang = asyncio.Event()
    calls = {"count": 0}
    notifications: list[str] = []
    app.notify = lambda message, **kwargs: notifications.append(message)

    async def resolve(_credential, _skills, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            first_started.set()
            await first_hang.wait()
            return {"effective_manifest_id": "stale-a"}
        return {"effective_manifest_id": "fresh-b"}

    app._submit = AsyncMock()
    with patch.object(copper_app_module, "resolve_skill_manifest", resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(first_started.wait(), timeout=2)
            task = asyncio.create_task(app._handle_submission("/review-board"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            app._load_skills()
            await asyncio.wait_for(task, timeout=2)
            await pilot.pause()
    assert not any("cancelled because another message" in message for message in notifications)


@pytest.mark.asyncio
async def test_worker_cancellation_without_replacement_recovers(tmp_path) -> None:
    """If the worker being waited on is cancelled with no replacement (e.g. a
    switch to a workspace with no skills), the invocation must not hang."""
    app = _skill_app(tmp_path)
    started = asyncio.Event()
    hang = asyncio.Event()
    empty_workspace = tmp_path / "empty"
    empty_workspace.mkdir()

    async def hangs_forever(_credential, _skills, **_kwargs):
        started.set()
        await hang.wait()

    app._submit = AsyncMock()
    with patch.object(copper_app_module, "resolve_skill_manifest", hangs_forever):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(started.wait(), timeout=2)
            task = asyncio.create_task(app._handle_submission("/review-board"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            app.workspace = empty_workspace
            app._load_skills()
            await asyncio.wait_for(task, timeout=2)
            await pilot.pause()
    assert app._skill_manifest_state == "idle"
    app._submit.assert_not_called()


@pytest.mark.asyncio
async def test_stale_sync_completion_after_newer_sync_is_discarded(tmp_path) -> None:
    """An old sync that *succeeds* late, after a newer one already succeeded, is ignored."""
    app = _skill_app(tmp_path)
    first_gate = asyncio.Event()
    calls = {"count": 0}

    async def resolve(_credential, _skills, **_kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            await first_gate.wait()
            return {"effective_manifest_id": "late-a"}
        return {"effective_manifest_id": "fresh-b"}

    with patch.object(copper_app_module, "resolve_skill_manifest", resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app._skill_manifest_state == "pending"
            # A second sync starts (e.g. a retry) before the first finishes.
            app._load_skills()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
            assert app.runtime.agent.skill_manifest_id == "fresh-b"
            # Now let the first (now stale) request complete.
            first_gate.set()
            await pilot.pause()
    assert app._skill_manifest_state == "ready"
    assert app.runtime.agent.skill_manifest_id == "fresh-b"


@pytest.mark.asyncio
async def test_missing_manifest_id_in_response_is_treated_as_failure(tmp_path) -> None:
    app = _skill_app(tmp_path)
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(return_value={"effective_manifest_id": ""}),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
    assert app.runtime.agent.skill_manifest_id is None
    assert "manifest id" in (app._skill_manifest_error or "")


@pytest.mark.asyncio
async def test_switching_workspace_to_one_without_skills_clears_manifest_id(
    tmp_path,
) -> None:
    app = _skill_app(tmp_path)
    empty_workspace = tmp_path / "empty"
    empty_workspace.mkdir()
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(return_value={"effective_manifest_id": "manifest-1"}),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
            assert app.runtime.agent.skill_manifest_id == "manifest-1"
            app.workspace = empty_workspace
            app._load_skills()
            await pilot.pause()
    assert app._skill_manifest_state == "idle"
    assert app.runtime.agent.skill_manifest_id is None


@pytest.mark.asyncio
async def test_login_resyncs_and_clears_previous_authentication_failure(
    tmp_path,
) -> None:
    """Reproduces the reviewer's repro: login after a failed, unauthenticated sync."""
    app = _skill_app(tmp_path)
    app.runtime.agent.credential = None  # start logged out
    credential = SimpleNamespace(base_url="https://example.invalid", api_key="k", fingerprint="f")
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture
    with (
        patch.object(
            copper_app_module,
            "resolve_skill_manifest",
            AsyncMock(return_value={"effective_manifest_id": "manifest-after-login"}),
        ),
        patch.object(copper_app_module.DeviceLogin, "login", AsyncMock(return_value=credential)),
        patch.object(copper_app_module, "HostedChatClient", lambda *a, **k: object()),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
            assert app._skill_manifest_error == "Not authenticated."
            await app._command("/auth login")
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
            assert app._skill_manifest_error is None
            assert app.runtime.agent.skill_manifest_id == "manifest-after-login"
            # The skill must now be usable without /skills retry.
            await app._handle_submission("/review-board")
    assert submitted
    assert app.runtime.agent.workflow == "review-board"


@pytest.mark.asyncio
async def test_logout_invalidates_manifest_and_reports_unauthenticated(tmp_path) -> None:
    app = _skill_app(tmp_path)
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(return_value={"effective_manifest_id": "manifest-1"}),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
            await app._command("/auth logout")
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
    assert app.runtime.agent.credential is None
    assert app.runtime.agent.skill_manifest_id is None
    assert app._skill_manifest_error == "Not authenticated."


@pytest.mark.asyncio
async def test_logout_during_in_flight_sync_cancels_it(tmp_path) -> None:
    app = _skill_app(tmp_path)
    started = asyncio.Event()
    hang = asyncio.Event()

    async def hangs_forever(_credential, _skills, **_kwargs):
        started.set()
        await hang.wait()

    with patch.object(copper_app_module, "resolve_skill_manifest", hangs_forever):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(started.wait(), timeout=2)
            assert app._skill_manifest_state == "pending"
            await app._command("/auth logout")
            await pilot.pause()
    assert app._skill_manifest_state == "failed"
    assert app._skill_manifest_error == "Not authenticated."
    assert app.runtime.agent.skill_manifest_id is None


@pytest.mark.asyncio
async def test_provider_gate_only_applies_to_copperpilot(tmp_path) -> None:
    """Claude Agent / Codex must not be blocked by a failed hosted manifest sync."""
    app = _skill_app(tmp_path)
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(side_effect=RuntimeError("manifest service down")),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
            # Set after mount: on_mount hydrates agent_selection from thread
            # state, same as switching providers at runtime via /provider.
            app.agent_selection = AgentSelection(provider=Provider.CLAUDE)
            await app._handle_submission("/review-board")
    assert submitted
    assert app.runtime.agent.workflow == "review-board"


@pytest.mark.asyncio
async def test_switching_back_to_copperpilot_still_enforces_manifest_gate(
    tmp_path,
) -> None:
    app = _skill_app(tmp_path)
    submitted: list[str] = []

    async def capture(value):
        submitted.append(value)

    app._submit = capture
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(side_effect=RuntimeError("manifest service down")),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
            # Hop to Claude Agent (unaffected) and back to CopperPilot.
            app.agent_selection = AgentSelection(provider=Provider.CLAUDE)
            await app._handle_submission("/review-board")
            app.agent_selection = AgentSelection(provider=Provider.COPPERPILOT)
            await app._handle_submission("/review-board")
    # The Claude Agent attempt went through (unaffected by the hosted
    # manifest failure); the CopperPilot attempt was refused and never
    # produced a second submission.
    assert submitted == ["Apply the Review Board skill."]


@pytest.mark.asyncio
async def test_builtin_skills_command_not_shadowed_by_same_named_skill(tmp_path) -> None:
    app = _skill_app(tmp_path, skill_id="skills")
    notifications: list[str] = []
    app.notify = lambda message, **kwargs: notifications.append(message)
    attempts = {"count": 0}

    async def flaky_resolve(_credential, _skills, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("boom")
        return {"effective_manifest_id": "manifest-after-retry"}

    with patch.object(copper_app_module, "resolve_skill_manifest", flaky_resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "failed")
            await app._command("/skills retry")
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
    # The retry reached the built-in dispatcher (and actually re-synced),
    # not the "skills" skill, which would have refused with no such effect.
    assert any("Retrying" in message for message in notifications)
    assert app.runtime.agent.workflow is None


@pytest.mark.asyncio
async def test_skill_named_after_another_builtin_command_is_still_shadowed(
    tmp_path,
) -> None:
    app = _skill_app(tmp_path, skill_id="clear")
    with patch.object(
        copper_app_module,
        "resolve_skill_manifest",
        AsyncMock(return_value={"effective_manifest_id": "m"}),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await _wait_until(pilot, lambda: app._skill_manifest_state == "ready")
            await app._handle_submission("/clear")
    # Dispatched as the built-in /clear, never as the "clear" skill.
    assert app.runtime.agent.workflow is None


@pytest.mark.asyncio
async def test_input_lost_during_sync_wait_is_visibly_cancelled_not_silent(
    tmp_path,
) -> None:
    """Submitting a second message while a skill waits on sync must be visible."""
    app = _skill_app(tmp_path)
    released = asyncio.Event()
    notifications: list[tuple[str, str | None]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs.get("severity")))

    async def delayed_resolve(_credential, _skills, **_kwargs):
        await released.wait()
        return {"effective_manifest_id": "late"}

    with patch.object(copper_app_module, "resolve_skill_manifest", delayed_resolve):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app._skill_manifest_state == "pending"
            first = app.run_worker(
                app._handle_submission("/review-board"),
                group="chat-submission",
                exclusive=True,
            )
            await pilot.pause()
            # A second submission replaces (cancels) the first via the same
            # exclusive worker group real chat input uses.
            app.run_worker(
                app._handle_submission("just chatting"),
                group="chat-submission",
                exclusive=True,
            )
            with contextlib.suppress(Exception):
                await first.wait()
            await pilot.pause()
            released.set()
            await pilot.pause()
    assert any(
        "cancelled" in message and severity == "warning" for message, severity in notifications
    )


@pytest.mark.asyncio
async def test_app_shutdown_during_sync_does_not_crash(tmp_path) -> None:
    app = _skill_app(tmp_path)
    started = asyncio.Event()
    hang = asyncio.Event()

    async def hangs_forever(_credential, _skills, **_kwargs):
        started.set()
        await hang.wait()

    with patch.object(copper_app_module, "resolve_skill_manifest", hangs_forever):
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await asyncio.wait_for(started.wait(), timeout=2)
            # Exiting the app context cancels the running worker; this must
            # not raise.
            del pilot


class _FakeWorker:
    """Minimal stand-in for a Textual ``Worker``: only ``.wait()`` is used."""

    def __init__(self, waiter) -> None:
        self._waiter = waiter

    async def wait(self) -> None:
        await self._waiter()


@pytest.mark.asyncio
async def test_await_worker_shielded_caller_cancel_does_not_cancel_worker() -> None:
    """Cancelling the caller must not stop the worker it was observing."""
    gate = asyncio.Event()
    finished = asyncio.Event()

    async def waiter() -> None:
        await gate.wait()
        finished.set()

    task = asyncio.create_task(_await_worker_shielded(_FakeWorker(waiter)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    await asyncio.wait_for(finished.wait(), timeout=1)


@pytest.mark.asyncio
async def test_await_worker_shielded_propagates_worker_cancellation() -> None:
    """The observed worker's own cancellation is reported to the caller, not hidden."""

    async def waiter() -> None:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _await_worker_shielded(_FakeWorker(waiter))


@pytest.mark.asyncio
async def test_await_worker_shielded_worker_cancellation_leaves_no_unhandled_exception() -> None:
    """The internal done-callback must not call ``.exception()`` on a cancelled Future."""
    errors: list[dict] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))

    async def waiter() -> None:
        raise asyncio.CancelledError()

    try:
        with pytest.raises(asyncio.CancelledError):
            await _await_worker_shielded(_FakeWorker(waiter))
        await asyncio.sleep(0)  # let the done-callback run
    finally:
        loop.set_exception_handler(previous)
    assert errors == []


@pytest.mark.asyncio
async def test_await_worker_shielded_propagates_worker_failure() -> None:
    """A worker exception must surface to the caller, not be swallowed as a bare wait."""

    async def waiter() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _await_worker_shielded(_FakeWorker(waiter))
