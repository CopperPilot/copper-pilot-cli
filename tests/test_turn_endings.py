"""However a turn ends, what the service wrote is shown: text that was held back comes first."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from acp.helpers import text_block
from test_acp_sessions import connect, hosted, until  # noqa: F401 - a fixture
from test_resume_protocol import Socket, client, dropped, frame, install, request

from copper_pilot_cli.copper_app import CopperPilotApp
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.copper_protocol import (
    CopperEvent,
    EventKind,
    HostedChatClient,
    ProtocolError,
)
from copper_pilot_cli.hosted_text import event_as_shown, message_as_shown
from copper_pilot_cli.langchain import CopperPilotAgent

# What came, and what has to be shown of it. The first word is shown at once.
PARTS = {
    "complete": ("Check <b>R1</b> first.\n\n", "Check **R1** first."),
    "in a tag": ("Check <b>R1", "Check <b>R1"),
    "in a link": ('See <a href="https://x?a=1&amp;', 'See <a href="https://x?a=1&'),
    "in code": ("Use:\n\n- ```html\n  <b>x</b>\n", "Use:\n\n- ```html\n  <b>x</b>"),
    "in a table": ("|a|b|\n|-|-|\n|1<br>2|", "|a|b|\n|-|-|\n|1 2|"),
    "at an entity": ("R1 &lt; 1k &am", "R1 < 1k &am"),
    "nothing before": ("<b>R1</b>", "**R1**"),
}
# The frames after the text. A stop is no frame.
ENDINGS: dict[str, list[Any]] = {
    "final": [frame("final", success=True)],
    "event": [frame(is_final=True, success=True)],
    "failed": [frame("final", success=False, error="Failed.")],
    "resumable": [frame("final", success=False, error="Moved.", response="Moved.", resumable=True)],
    "error": ['{"type": "error", "error": {"message": "Out of order."}}'],
    "not json": ["{"],
    "dropped": [dropped()],
    "silence": [],
    "stop": [],
}


async def outcome(chat: HostedChatClient, stop: asyncio.Event | None) -> list[CopperEvent]:
    """All a reader gets that does nothing about a cancellation."""
    events: list[CopperEvent] = []

    async def read() -> None:
        async for event in chat.stream(request(), lambda _request: asyncio.sleep(0)):
            events.append(event)

    reading = asyncio.create_task(read())
    if stop is not None:
        await asyncio.wait_for(stop.wait(), 5)
        await asyncio.sleep(0.01)
        reading.cancel()
    (result,) = await asyncio.wait_for(asyncio.gather(reading, return_exceptions=True), 5)
    assert stop is None or isinstance(result, asyncio.CancelledError)
    assert result is None or isinstance(result, (ProtocolError, asyncio.CancelledError))
    return events


class Watched(Socket):
    """Says when every frame was read."""

    def __init__(self, frames: list[Any]) -> None:
        super().__init__(frames)
        self.read = asyncio.Event()

    async def recv(self) -> Any:
        if not self.frames:
            self.read.set()
        return await super().recv()


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("field", ["response", "status_update"])
async def test_held_text_comes_before_the_end(
    monkeypatch: pytest.MonkeyPatch, field: str, part: str, ending: str
) -> None:
    source, shown = PARTS[part]
    socket = Watched([frame(**{field: source}), *ENDINGS[ending]])
    install(monkeypatch, socket)
    chat = client()
    chat.idle_frame_timeout = 0.05 if ending == "silence" else 5
    events = await outcome(chat, socket.read if ending == "stop" else None)
    kind = EventKind.TEXT if field == "response" else EventKind.STATUS
    texts = [{"data": item.data, "marks": item.marks} for item in events if item.kind is kind]
    marked = [{**item, "marks": [[*_plain(mark)] for mark in item["marks"]]} for item in texts]
    assert "".join(map(event_as_shown, marked)) == shown
    assert all(item.preview is (field == "status_update") for item in events if item.kind is kind)
    last = [item.kind for item in events if item.kind in {EventKind.FINAL, EventKind.ERROR}]
    assert not last or events[-1].kind is last[0], "the text comes before it"


def _plain(mark: Any) -> tuple[Any, ...]:
    return mark.start, mark.end, mark.title, mark.key, mark.shown


async def test_a_preview_is_not_repeated_after_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Check <b>R1</b>"
    install(monkeypatch, Socket([frame(status_update=text), frame("final", response=text)]))
    events = await outcome(client(), None)
    assert [(item.kind, item.data) for item in events[:-1]] == [
        (EventKind.STATUS, "Check "),
        (EventKind.TEXT, text),
    ]


@pytest.mark.parametrize("ending", ["stop", "final", "event", "dropped"])
async def test_an_acp_client_gets_it_and_it_is_saved(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    hosted: Any,  # noqa: F811
    ending: str,
) -> None:
    del hosted
    source, shown = PARTS["complete"]
    socket = Watched([frame(response=source), *ENDINGS[ending]])
    if ending == "dropped":  # and the next attempt has the rest
        socket.frames.append(frame("final", response=" Then <i>R2</i>.", success=True))
        shown += " Then *R2*."
    install(monkeypatch, socket)
    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)
    monkeypatch.setattr(HostedChatClient, "heartbeat", lambda _self: asyncio.sleep(0, True))
    monkeypatch.setattr("copper_pilot_cli.copper_graph._jitter", lambda _delay: 0.0)
    agent = await connect(opt_in=False)
    conn: Any = agent.conn

    def answer() -> str:
        kind = "agent_message_chunk"
        return "".join(i.content.text for i in conn.updates if i.session_update == kind)

    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    turn = asyncio.create_task(agent.prompt(session, [text_block("What first?")]))
    if ending == "stop":
        await until(lambda: answer() == "Check ")
        await agent.cancel(session)
    result = await asyncio.wait_for(turn, 20)
    assert result.stop_reason == ("cancelled" if ending == "stop" else "end_turn")
    assert answer() == shown
    made = agent._new_agent(agent.sessions[session], agent._require_credential())
    async with create_copper_graph(made) as runtime:
        config = runtime.config(session, tmp_path)
        if ending == "stop":
            journal = await runtime.unfinished_turn(config)
            assert journal is not None and journal.assistant_text == source.rstrip()
        else:
            messages = (await runtime.aget_state(config)).values["messages"]
            assert message_as_shown(messages[-1]) == shown


async def test_the_terminal_shows_it_when_a_turn_is_stopped(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    hosted: Any,  # noqa: F811
) -> None:
    del hosted
    source, shown = PARTS["complete"]
    install(monkeypatch, Watched([frame(response=source)]))
    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        app = CopperPilotApp(runtime, agent.tool_broker, tmp_path, "chat")
        async with asyncio.timeout(20), app.run_test(size=(100, 30)):
            await app._submit("What first?")
            await until(lambda: app._last_assistant_content == "Check ")
            await until(lambda: app._assistant is not None and app._assistant.is_mounted)
            await app.action_cancel_or_quit()
            await until(lambda: app._turn_task is None)
            assert app._last_assistant_content == shown
        journal = await runtime.unfinished_turn(runtime.config("chat", tmp_path))
        assert journal is not None and journal.assistant_text == source.rstrip()
