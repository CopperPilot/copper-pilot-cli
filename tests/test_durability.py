"""Client-side turn durability: classification, close codes, retry, backgrounding."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidHandshake, InvalidStatus
from websockets.frames import Close
from websockets.http11 import Response

from copper_pilot_cli import copper_background, copper_graph
from copper_pilot_cli.copper_background import (
    OUTPUT_LIMIT_ERROR,
    BackgroundProcessManager,
    run_shell,
)
from copper_pilot_cli.copper_graph import (
    BACKGROUND_CONTINUATION_PREAMBLE,
    CANCELLED_CONTEXT,
    MAX_TURN_ATTEMPTS,
    RESUME_PREFIX,
    RETRY_EVENT,
    create_copper_graph,
    retry_label,
)
from copper_pilot_cli.copper_protocol import (
    IDLE_FRAME_TIMEOUT_ENV,
    ChatRequest,
    CopperEffort,
    CopperEvent,
    CopperMode,
    EventKind,
    HostedChatClient,
    ProtocolError,
    ToolRequest,
    classify_error,
    idle_frame_timeout,
)
from copper_pilot_cli.copper_status_events import COPPER_CONTEXT_KEY
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker

PY = sys.executable


def py(code: str) -> str:
    return f'"{PY}" -c "{code}"'


def request() -> ChatRequest:
    return ChatRequest(
        query="review this",
        workspace_path="/tmp/project",  # noqa: S108
        conversation_id="conversation",
        mode=CopperMode.AGENT,
    )


def dropped(code: int = 1011, reason: str = "pod restart") -> ConnectionClosedError:
    return ConnectionClosedError(Close(code, reason), None)


def refused(status: int) -> InvalidStatus:
    """The websockets exception for a handshake answered with an HTTP status."""
    return InvalidStatus(Response(status, "Service Unavailable", Headers()))


# ------------------------------------------------------------ classification


@pytest.mark.parametrize(
    ("exc", "kind", "retryable"),
    [
        (ProtocolError("t", code="CHAT_FIRST_FRAME_TIMEOUT"), "timeout", True),
        (ProtocolError("t", code="CHAT_IDLE_TIMEOUT"), "timeout", True),
        (ProtocolError("d", code="STREAM_ENDED_WITHOUT_FINAL"), "connection", True),
        (ProtocolError("i", code="chat_request_invalid", status=400), "invalid_request", False),
        (ProtocolError("p", code="PAYLOAD_TOO_LARGE"), "payload_too_large", False),
        (ProtocolError("p", code="http_413", status=413), "payload_too_large", False),
        (ProtocolError("a", code="http_401", status=401), "authentication", False),
        (ProtocolError("u", code="http_402", status=402), "usage_limit", False),
        (ProtocolError("r", code="http_429", status=429), "rate_limit", True),
        (ProtocolError("s", code="http_500", status=500), "server", True),
        (ProtocolError("s", code="http_500", status=500, retryable=False), "server", False),
        (ProtocolError("b", code="http_422", status=422), "invalid_request", False),
        (ProtocolError("malformed"), "protocol", False),
        (TimeoutError(), "timeout", True),
        (dropped(), "connection", True),
        (ConnectionResetError("reset"), "network", True),
        (refused(503), "server", True),
        (refused(502), "server", True),
        (refused(429), "rate_limit", True),
        (refused(401), "authentication", False),
        (refused(403), "authentication", False),
        (refused(402), "usage_limit", False),
        (refused(404), "invalid_request", False),
        (InvalidHandshake("connection closed while reading HTTP status line"), "connection", True),
        (ValueError("odd"), "unknown", False),
        (asyncio.CancelledError(), "aborted", False),
    ],
)
def test_classify_error_mirrors_desktop_categories(exc, kind, retryable) -> None:
    info = classify_error(exc)
    assert info.type == kind
    assert info.retryable is retryable


def test_classify_connection_closed_names_the_close_code() -> None:
    assert "close code 1011 received: pod restart" in classify_error(dropped()).message
    assert "no close frame" in classify_error(ConnectionClosedError(None, None)).message


def test_retry_labels_read_naturally() -> None:
    info = classify_error(ProtocolError("gone", code="STREAM_ENDED_WITHOUT_FINAL"))
    assert retry_label("scheduled", 2, 4, 5.0, info, True) == "Retrying (1/3) in 5s: gone"
    assert retry_label("restarted", 2, 4, 0, None, True) == "Restarting attempt 2/4"
    assert retry_label("failed", 4, 4, 0, info, False) == "Attempt 4/4 failed: gone"


# --------------------------------------------------------------- transport


class _Socket:
    def __init__(self, frames: list[Any], *, send_error: BaseException | None = None) -> None:
        self.frames = list(frames)
        self.send_error = send_error
        self.sent: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def send(self, value):
        self.sent.append(value)
        if self.send_error is not None and '"tool_result"' in value:
            raise self.send_error

    async def recv(self):
        item = self.frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.mark.asyncio
async def test_drop_between_frames_reports_close_code(monkeypatch) -> None:
    socket = _Socket(
        [json.dumps({"type": "event", "chat_response": {"response": "hi"}}), dropped()]
    )
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", lambda *a, **k: socket)
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")
    events = []
    with pytest.raises(ProtocolError) as caught:
        async for event in client.stream(request(), lambda _request: None):
            events.append(event)
    assert [event.kind for event in events] == [EventKind.TEXT]
    assert caught.value.code == "STREAM_ENDED_WITHOUT_FINAL"
    assert caught.value.retryable is True
    assert "close code 1011 received: pod restart" in str(caught.value)


@pytest.mark.asyncio
async def test_drop_while_sending_tool_result_reports_close_code(monkeypatch) -> None:
    socket = _Socket(
        [
            json.dumps(
                {
                    "type": "event",
                    "chat_response": {
                        "tool_request": {
                            "tool_call_id": "call-1",
                            "tool_name": "read_file",
                            "arguments": {"file_path": "a.txt"},
                        }
                    },
                }
            )
        ],
        send_error=ConnectionClosedError(None, None),
    )
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", lambda *a, **k: socket)
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")

    async def handler(_request):
        return {"result": "content"}

    events = []
    with pytest.raises(ProtocolError, match="no close frame") as caught:
        async for event in client.stream(request(), handler):
            events.append(event)
    # The tool ran; its result is still reported (marked undelivered) so the
    # journal records it as completed and a resume does not run it again.
    assert [event.kind for event in events] == [EventKind.TOOL_REQUEST, EventKind.TOOL_RESULT]
    assert events[1].data == {
        "tool_call_id": "call-1",
        "tool_name": "read_file",
        "result": {"result": "content"},
        "delivered": False,
    }
    assert caught.value.resume_reason == "tool_result_undeliverable"


class _StallingSocket(_Socket):
    """Sends its frames, then keeps the socket open and never sends again."""

    async def recv(self):
        if self.frames:
            return await super().recv()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_stalled_upstream_surfaces_as_an_error_instead_of_hanging(monkeypatch) -> None:
    # rea-hardware saw turns where the hosted side stopped sending for 30+ min
    # while the socket (and its keepalive) stayed up; the prompt never returned.
    monkeypatch.setenv(IDLE_FRAME_TIMEOUT_ENV, "0.05")
    socket = _StallingSocket(
        [json.dumps({"type": "event", "chat_response": {"status_update": "Working"}})]
    )
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", lambda *a, **k: socket)
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")

    async def drain() -> None:
        async for _event in client.stream(request(), lambda _request: None):
            pass

    with pytest.raises(ProtocolError) as caught:
        await asyncio.wait_for(drain(), timeout=5)
    assert caught.value.code == "CHAT_IDLE_TIMEOUT"
    assert caught.value.retryable is True
    assert "no data for 0.05 s" in str(caught.value)
    assert classify_error(caught.value).type == "timeout"


def test_idle_frame_timeout_is_finite_by_default_and_configurable(monkeypatch) -> None:
    monkeypatch.delenv(IDLE_FRAME_TIMEOUT_ENV, raising=False)
    default = idle_frame_timeout()
    assert default is not None and 0 < default <= 30 * 60
    monkeypatch.setenv(IDLE_FRAME_TIMEOUT_ENV, "120")
    assert idle_frame_timeout() == 120
    monkeypatch.setenv(IDLE_FRAME_TIMEOUT_ENV, "0")
    assert idle_frame_timeout() is None
    monkeypatch.setenv(IDLE_FRAME_TIMEOUT_ENV, "soon")
    assert idle_frame_timeout() == default


@pytest.mark.asyncio
async def test_first_frame_timeout_carries_a_code(monkeypatch) -> None:
    class Socket(_Socket):
        async def recv(self):
            await asyncio.sleep(1)

    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", lambda *a, **k: Socket([]))
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")
    client.first_frame_timeout = 0.01
    with pytest.raises(ProtocolError) as caught:
        _ = [event async for event in client.stream(request(), lambda _request: None)]
    assert caught.value.code == "CHAT_FIRST_FRAME_TIMEOUT"


@pytest.mark.asyncio
async def test_pre_first_event_retry_skips_deterministic_failures(monkeypatch) -> None:
    attempts = 0

    def connect(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        return _Socket(
            [
                json.dumps(
                    {
                        "type": "error",
                        "code": "chat_request_invalid",
                        "status": 400,
                        "message": "bad",
                    }
                )
            ]
        )

    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", connect)
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")
    with pytest.raises(ProtocolError):
        _ = [event async for event in client.stream(request(), lambda _request: None)]
    assert attempts == 1


@pytest.mark.asyncio
async def test_pre_first_event_retry_covers_a_refused_handshake(monkeypatch) -> None:
    attempts = 0

    def connect(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise refused(503)
        return _Socket([json.dumps({"type": "final", "success": True})])

    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", connect)
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")
    events = [event async for event in client.stream(request(), lambda _request: None)]
    assert attempts == 2
    assert events[-1].kind is EventKind.FINAL


@pytest.mark.asyncio
async def test_pre_first_event_retry_gives_up_on_a_refused_auth_handshake(monkeypatch) -> None:
    attempts = 0

    def connect(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise refused(401)

    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", connect)
    client = HostedChatClient("https://example.test", "cf_live_key", "fingerprint")
    with pytest.raises(InvalidStatus):
        _ = [event async for event in client.stream(request(), lambda _request: None)]
    assert attempts == 1


# ------------------------------------------------------------------- graph


@dataclass
class ScriptedAgent:
    """Fake hosted agent whose attempts are scripted lists of events or exceptions."""

    attempts: list[list[Any]]
    mode: CopperMode = CopperMode.AGENT
    effort: CopperEffort = CopperEffort.BALANCED
    cancel_requested: bool = False
    tool_broker: Any = None
    inputs: list[list[Any]] = field(default_factory=list)
    payloads: list[dict[str, Any]] = field(default_factory=list)
    cancel_on_attempt: int | None = None
    conversation_id: str = "conversation"
    conversations: list[str] = field(default_factory=list)

    async def astream_events_raw(self, value):
        self.inputs.append(list(value["messages"]))
        self.payloads.append(dict(value))
        self.conversations.append(self.conversation_id)
        script = self.attempts.pop(0)
        for item in script:
            if isinstance(item, BaseException):
                if self.cancel_on_attempt == len(self.inputs):
                    self.cancel_requested = True
                raise item
            yield item

    async def acancel(self):
        self.cancel_requested = True


def tool_request(identifier: str = "call-1") -> CopperEvent:
    return CopperEvent(
        EventKind.TOOL_REQUEST,
        ToolRequest(tool_call_id=identifier, tool_name="read_file", arguments={"file_path": "a"}),
    )


def tool_result(identifier: str = "call-1") -> CopperEvent:
    return CopperEvent(
        EventKind.TOOL_RESULT,
        {"tool_call_id": identifier, "tool_name": "read_file", "result": {"result": "(sch)"}},
    )


DROP = ProtocolError(
    "Chat socket closed before a final response (close code 1011 received).",
    code="STREAM_ENDED_WITHOUT_FINAL",
    retryable=True,
)


async def run_graph(agent, monkeypatch, tmp_path, *, thread: str = "t"):
    monkeypatch.setenv("COPPER_PILOT_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("copper_pilot_cli.sessions._db_path", None)
    monkeypatch.setattr(copper_graph, "RETRY_BACKOFF_SECONDS", (0.0,) * MAX_TURN_ATTEMPTS)
    monkeypatch.setattr(copper_graph, "IMMEDIATE_RESUME_MAX_DELAY", 0.0)
    workspace = tmp_path / "project"
    workspace.mkdir(exist_ok=True)
    async with create_copper_graph(agent) as runtime:
        config = runtime.config(thread, workspace)
        events = [
            data
            async for _ns, mode, data in runtime.astream(
                {"messages": [HumanMessage(content="Review it")], "copper_mode": "agent"},
                config,
            )
            if mode == "custom" and isinstance(data, dict)
        ]
        state = await runtime.aget_state(config)
    return events, state.values["messages"]


def retry_stages(events: list[dict[str, Any]]) -> list[tuple[str, int, bool]]:
    return [
        (e["data"]["stage"], e["data"]["attempt"], e["data"]["will_retry"])
        for e in events
        if e["type"] == RETRY_EVENT
    ]


@pytest.mark.asyncio
async def test_dropped_stream_resumes_with_partial_transcript(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent(
        [
            [
                CopperEvent(EventKind.TEXT, "Partial "),
                tool_request(),
                tool_result(),
                CopperEvent(EventKind.TEXT, "tail"),
                DROP,
            ],
            [
                CopperEvent(EventKind.TEXT, " done."),
                CopperEvent(EventKind.FINAL, {"success": True}),
            ],
        ]
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert retry_stages(events) == [
        ("failed", 1, True),
        ("scheduled", 2, True),
        ("restarted", 2, True),
    ]
    assert not [e for e in events if e["type"] == "copper.error"]

    # The resume resends the ORIGINAL request with the journal, not a
    # stitched transcript.
    assert [message.content for message in agent.inputs[1]] == ["Review it"]
    first, second = agent.payloads
    assert "resume" not in first
    resume = second["resume"]
    assert second["turn_id"] != first["turn_id"]
    assert resume["root_turn_id"] == first["turn_id"]
    assert resume["previous_turn_id"] == first["turn_id"]
    assert resume["attempt"] == 1
    assert resume["reason"] == "connection_lost"
    assert resume["assistant_text"] == "Partial tail"
    assert resume["tool_events"] == [
        {
            "tool_call_id": "call-1",
            "tool_name": "read_file",
            "arguments": {"file_path": "a"},
            "status": "completed",
            "result": "(sch)",
        }
    ]

    assert [type(message).__name__ for message in messages] == [
        "HumanMessage",
        "AIMessage",
        "ToolMessage",
        "AIMessage",
    ]
    assert messages[1].tool_calls[0]["id"] == "call-1"
    assert messages[-1].content == "tail done."
    assert COPPER_CONTEXT_KEY not in messages[-1].additional_kwargs


@pytest.mark.asyncio
async def test_legacy_stitched_resume_when_turn_resume_is_disabled(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("COPPER_PILOT_TURN_RESUME", "0")
    agent = ScriptedAgent(
        [
            [CopperEvent(EventKind.TEXT, "Partial "), tool_request(), tool_result(), DROP],
            [CopperEvent(EventKind.TEXT, "done"), CopperEvent(EventKind.FINAL, {"success": True})],
        ]
    )
    _events, _messages = await run_graph(agent, monkeypatch, tmp_path)
    resumed = agent.inputs[1]
    assert "resume" not in agent.payloads[1]
    assert resumed[-1].content == f"{RESUME_PREFIX}Review it"
    assert "[Completed before the interruption: read_file (ok)]" in resumed[-2].content
    assert any(isinstance(message, ToolMessage) for message in resumed)


@pytest.mark.asyncio
async def test_deterministic_failure_persists_partial_work_without_retry(
    monkeypatch, tmp_path
) -> None:
    agent = ScriptedAgent(
        [
            [
                CopperEvent(EventKind.TEXT, "half"),
                tool_request(),
                ProtocolError("Request invalid.", code="chat_request_invalid", status=400),
            ]
        ]
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert retry_stages(events) == [("failed", 1, False)]
    errors = [e for e in events if e["type"] == "copper.error"]
    assert len(errors) == 1
    assert errors[0]["data"]["message"] == "Request invalid."
    assert errors[0]["data"]["type"] == "invalid_request"
    assert errors[0]["data"]["status"] == 400
    assert len(agent.inputs) == 1

    assert messages[1].tool_calls[0]["id"] == "call-1"
    assert isinstance(messages[2], ToolMessage) and messages[2].status == "error"
    assert messages[-1].additional_kwargs[COPPER_CONTEXT_KEY] == (
        "[Turn interrupted before completion: Request invalid.]"
    )


@pytest.mark.asyncio
async def test_refused_reconnect_after_a_drop_is_retried(monkeypatch, tmp_path) -> None:
    # The T3 Code failure: the pod restarts mid-stream, the reconnect 5 s later is
    # refused with HTTP 503 while the backend is still coming back, and the next
    # attempt succeeds. Before the fix the 503 was "unknown" and ended the turn.
    agent = ScriptedAgent(
        [
            [CopperEvent(EventKind.TEXT, "Half"), DROP],
            [refused(503)],
            [CopperEvent(EventKind.TEXT, "done"), CopperEvent(EventKind.FINAL, {"success": True})],
        ]
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)
    stages = retry_stages(events)
    assert ("failed", 1, True) in stages
    assert ("failed", 2, True) in stages
    assert stages[-1] == ("restarted", 3, True)
    assert len(agent.inputs) == 3
    assert not [e for e in events if e["type"] == "copper.error"]
    assert isinstance(messages[-1], AIMessage)
    assert "done" in str(messages[-1].content)


@pytest.mark.asyncio
async def test_retries_are_exhausted_after_max_attempts(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent([[DROP] for _ in range(MAX_TURN_ATTEMPTS)])
    events, messages = await run_graph(agent, monkeypatch, tmp_path)
    stages = retry_stages(events)
    assert stages[-1] == ("failed", MAX_TURN_ATTEMPTS, False)
    assert len(agent.inputs) == MAX_TURN_ATTEMPTS
    errors = [e for e in events if e["type"] == "copper.error"]
    assert len(errors) == 1
    assert "close code 1011" in errors[0]["data"]["message"]
    assert messages[-1].additional_kwargs[COPPER_CONTEXT_KEY].startswith("[Turn interrupted")


@pytest.mark.asyncio
async def test_hosted_error_frame_is_forwarded_once_when_terminal(monkeypatch, tmp_path) -> None:
    payload = {"message": "Upgrade to a paid plan.", "status": 402, "block_reason": "weekly"}
    agent = ScriptedAgent(
        [
            [
                CopperEvent(EventKind.ERROR, payload),
                ProtocolError("Upgrade to a paid plan.", status=402, retryable=False),
            ]
        ]
    )
    events, _messages = await run_graph(agent, monkeypatch, tmp_path)
    errors = [e for e in events if e["type"] == "copper.error"]
    assert [e["data"] for e in errors] == [payload]
    assert len(agent.inputs) == 1


@pytest.mark.asyncio
async def test_refused_usage_handshake_reports_its_status(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent([[refused(402)]])
    events, _messages = await run_graph(agent, monkeypatch, tmp_path)
    (error,) = [e for e in events if e["type"] == "copper.error"]
    assert error["data"]["status"] == 402
    assert error["data"]["type"] == "usage_limit"
    assert len(agent.inputs) == 1


@pytest.mark.asyncio
async def test_retryable_hosted_error_frame_is_held_back_until_retry_succeeds(
    monkeypatch, tmp_path
) -> None:
    agent = ScriptedAgent(
        [
            [
                CopperEvent(EventKind.ERROR, {"message": "overloaded", "status": 503}),
                ProtocolError("overloaded", status=503),
            ],
            [CopperEvent(EventKind.TEXT, "ok"), CopperEvent(EventKind.FINAL, {"success": True})],
        ]
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)
    assert not [e for e in events if e["type"] == "copper.error"]
    assert messages[-1].content == "ok"


@pytest.mark.asyncio
async def test_cancelled_turn_is_not_retried_and_keeps_progress(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent(
        [[CopperEvent(EventKind.TEXT, "working"), DROP], [CopperEvent(EventKind.TEXT, "never")]],
        cancel_on_attempt=1,
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)
    assert retry_stages(events) == []
    assert not [e for e in events if e["type"] == "copper.error"]
    assert len(agent.inputs) == 1
    assert messages[-1].content == "working"
    assert messages[-1].additional_kwargs[COPPER_CONTEXT_KEY] == CANCELLED_CONTEXT


@pytest.mark.asyncio
async def test_background_processes_feed_a_continuation_turn(monkeypatch, tmp_path) -> None:
    manager = BackgroundProcessManager()
    started = await run_shell(
        py("import time; time.sleep(0.3); print('bg done')"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.05,
    )
    assert started["background"] is True
    agent = ScriptedAgent(
        [
            [CopperEvent(EventKind.TEXT, "Started it."), CopperEvent(EventKind.FINAL, {})],
            [CopperEvent(EventKind.TEXT, "Process finished."), CopperEvent(EventKind.FINAL, {})],
        ],
        tool_broker=SimpleNamespace(background=manager),
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    waiting = [e for e in events if e.get("title") == "background_processes_waiting"]
    assert waiting and "1 background process" in waiting[0]["data"]
    continuation = agent.inputs[1][-1]
    assert isinstance(continuation, HumanMessage)
    assert continuation.content.startswith(BACKGROUND_CONTINUATION_PREAMBLE)
    assert "bg done" in continuation.content
    assert '"status": "completed"' in continuation.content
    assert messages[-1].content == "Started it.Process finished."
    assert "bg done" in messages[-1].additional_kwargs[COPPER_CONTEXT_KEY]
    assert not manager.has_running()
    assert manager.processes() == []


@pytest.mark.asyncio
async def test_background_process_that_finishes_before_the_final_frame_still_resumes(
    monkeypatch, tmp_path
) -> None:
    """A shell that exits while the model is still working must resume the agent.

    Waiting only for processes that are still running drops the output. The
    tool result already told the model the client would deliver it.
    """
    manager = BackgroundProcessManager()
    started = await run_shell(
        py("import time; time.sleep(0.15); print('early done')"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.05,
    )
    assert started["background"] is True
    await manager.wait_all()
    assert not manager.has_running()
    assert manager.processes()[0]["status"] == "completed"

    agent = ScriptedAgent(
        [
            [CopperEvent(EventKind.TEXT, "Started it."), CopperEvent(EventKind.FINAL, {})],
            [CopperEvent(EventKind.TEXT, "Saw the output."), CopperEvent(EventKind.FINAL, {})],
        ],
        tool_broker=SimpleNamespace(background=manager),
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert [e for e in events if e.get("title") == "background_processes_waiting"] == []
    assert len(agent.inputs) == 2
    continuation = agent.inputs[1][-1]
    assert isinstance(continuation, HumanMessage)
    assert continuation.content.startswith(BACKGROUND_CONTINUATION_PREAMBLE)
    assert "early done" in continuation.content
    assert '"status": "completed"' in continuation.content
    assert messages[-1].content == "Started it.Saw the output."
    assert "early done" in messages[-1].additional_kwargs[COPPER_CONTEXT_KEY]
    assert manager.processes() == []


@pytest.mark.asyncio
async def test_finished_and_running_background_processes_resume_together(
    monkeypatch, tmp_path
) -> None:
    manager = BackgroundProcessManager()
    early = await run_shell(
        py("import time; time.sleep(0.1); print('early')"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.02,
    )
    assert early["background"] is True
    await manager.wait_all()
    assert not manager.has_running()
    # Long enough that it is still running when the first turn ends, even on
    # a loaded CI runner (0.4 s raced the turn on ubuntu 3.13).
    late = await run_shell(
        py("import time; time.sleep(3); print('late')"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.05,
    )
    assert late["background"] is True
    assert manager.has_running()

    agent = ScriptedAgent(
        [
            [CopperEvent(EventKind.TEXT, "Started both."), CopperEvent(EventKind.FINAL, {})],
            [CopperEvent(EventKind.TEXT, "Both done."), CopperEvent(EventKind.FINAL, {})],
        ],
        tool_broker=SimpleNamespace(background=manager),
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    waiting = [e for e in events if e.get("title") == "background_processes_waiting"]
    assert waiting and "1 background process" in waiting[0]["data"]
    continuation = agent.inputs[1][-1].content
    assert "early" in continuation and "late" in continuation
    assert messages[-1].content == "Started both.Both done."
    assert manager.processes() == []


@pytest.mark.skipif(sys.platform == "win32", reason="process-group signals are POSIX-only")
@pytest.mark.asyncio
async def test_background_process_killed_before_the_final_frame_does_not_resume(
    monkeypatch, tmp_path
) -> None:
    manager = BackgroundProcessManager()
    started = await run_shell(
        py("import time; time.sleep(30)"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.05,
    )
    assert started["background"] is True
    os.killpg(os.getpgid(started["pid"]), signal.SIGKILL)
    await manager.wait_all()
    assert manager.processes()[0]["status"] == "killed"

    agent = ScriptedAgent(
        [
            [CopperEvent(EventKind.TEXT, "Started it."), CopperEvent(EventKind.FINAL, {})],
            [CopperEvent(EventKind.TEXT, "should not run"), CopperEvent(EventKind.FINAL, {})],
        ],
        tool_broker=SimpleNamespace(background=manager),
    )
    _events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert len(agent.inputs) == 1
    assert messages[-1].content == "Started it."
    assert messages[-1].additional_kwargs[COPPER_CONTEXT_KEY] == CANCELLED_CONTEXT
    assert manager.processes() == []


FAILED_FINAL = {
    "success": False,
    "error": "CopperPilot ran into an error.",
    "usage": {"tokens_input": 0, "tokens_output": 0, "processing_time_ms": 300_400},
    "model": "gemini-4-argon",
}


def failed_attempt(text: str = "Working.") -> list[Any]:
    """The hosted 300 s cap: generic error copy echoed as text, then a failed final."""
    return [
        CopperEvent(EventKind.TEXT, text),
        CopperEvent(EventKind.STATUS, "Planning next moves"),
        CopperEvent(EventKind.TEXT, "CopperPilot ran into an error."),
        CopperEvent(EventKind.FINAL, FAILED_FINAL),
    ]


@pytest.mark.asyncio
async def test_failed_final_is_retried_with_the_partial_transcript(monkeypatch, tmp_path) -> None:
    # rea-hardware: turns 5-30 min in ended with only "CopperPilot ran into an
    # error." (hosted 300 s model-silence cap) and lost all their work.
    agent = ScriptedAgent(
        [
            [tool_request(), tool_result(), *failed_attempt("Halfway.")],
            [
                CopperEvent(EventKind.TEXT, " Done."),
                CopperEvent(EventKind.FINAL, {"success": True}),
            ],
        ]
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert retry_stages(events) == [
        ("failed", 1, True),
        ("scheduled", 2, True),
        ("restarted", 2, True),
    ]
    assert not [e for e in events if e["type"] == "copper.error"]
    finals = [e for e in events if e["type"] == "copper.final"]
    assert [final["data"]["success"] for final in finals] == [True]
    resume = agent.payloads[1]["resume"]
    assert [message.content for message in agent.inputs[1]] == ["Review it"]
    assert resume["assistant_text"] == "Halfway."
    assert [event["status"] for event in resume["tool_events"]] == ["completed"]
    assert messages[-1].content == "Halfway. Done."


@pytest.mark.asyncio
async def test_exhausted_failed_finals_surface_the_known_detail(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent([failed_attempt() for _ in range(MAX_TURN_ATTEMPTS)])
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert len(agent.inputs) == MAX_TURN_ATTEMPTS
    assert retry_stages(events)[-1] == ("failed", MAX_TURN_ATTEMPTS, False)
    (error,) = [e for e in events if e["type"] == "copper.error"]
    assert error["data"]["message"] == (
        "CopperPilot ran into an error. (the hosted turn failed after 300 s on "
        "gemini-4-argon; the service sent no further detail.) "
        f"[all {MAX_TURN_ATTEMPTS} attempts failed the same way]"
    )
    assert error["data"]["code"] == "HOSTED_TURN_FAILED"
    assert error["data"]["type"] == "server"
    assert not [e for e in events if e["type"] == "copper.final"]
    assert messages[-1].additional_kwargs[COPPER_CONTEXT_KEY].startswith("[Turn interrupted")


TOO_LARGE = ProtocolError(
    "This conversation is too large to continue. Start a new chat and try again.",
    code="chat_request_too_large",
    status=413,
)


@pytest.mark.asyncio
async def test_resume_refused_as_too_large_continues_on_a_fresh_conversation(
    monkeypatch, tmp_path
) -> None:
    # rea-hardware validate arch.review on an RK3566 tablet: the hosted turn
    # failed after 698 s of tool work, and the resume was refused within
    # 245 ms because the hosted conversation history was too large.
    agent = ScriptedAgent(
        [
            [tool_request(), tool_result(), *failed_attempt("Halfway.")],
            [CopperEvent(EventKind.ERROR, {"message": "too large", "status": 413}), TOO_LARGE],
            [
                CopperEvent(EventKind.TEXT, " Done."),
                CopperEvent(EventKind.FINAL, {"success": True}),
            ],
        ]
    )
    events, messages = await run_graph(agent, monkeypatch, tmp_path)

    assert agent.conversations[0] == agent.conversations[1] == "conversation"
    assert agent.conversations[2] != "conversation"
    assert agent.conversation_id == agent.conversations[2]
    assert not [e for e in events if e["type"] == "copper.error"]
    resume = agent.payloads[2]["resume"]
    assert resume["attempt"] == 2
    assert [event["tool_call_id"] for event in resume["tool_events"]] == ["call-1"]
    assert messages[-1].content == "Halfway. Done."


@pytest.mark.asyncio
async def test_too_large_on_a_fresh_conversation_ends_the_turn(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent([[TOO_LARGE], [TOO_LARGE], [CopperEvent(EventKind.TEXT, "never")]])
    events, _messages = await run_graph(agent, monkeypatch, tmp_path)

    assert len(agent.inputs) == 2
    assert agent.conversations[0] != agent.conversations[1]
    (error,) = [e for e in events if e["type"] == "copper.error"]
    assert error["data"]["status"] == 413


@pytest.mark.asyncio
async def test_local_payload_limit_does_not_start_a_fresh_conversation(
    monkeypatch, tmp_path
) -> None:
    local = ProtocolError("Chat history is too large to send.", code="PAYLOAD_TOO_LARGE")
    agent = ScriptedAgent([[local], [CopperEvent(EventKind.TEXT, "never")]])
    _events, _messages = await run_graph(agent, monkeypatch, tmp_path)
    assert agent.conversations == ["conversation"]


@pytest.mark.asyncio
async def test_final_error_names_what_earlier_attempts_saw(monkeypatch, tmp_path) -> None:
    # rea-hardware, 2026-10-30: during a hosted outage every attempt failed
    # differently (dropped sockets, HTTP 503, restarts) but the turn error
    # only carried the last attempt's generic copy.
    monkeypatch.setattr(copper_graph, "MAX_AUTO_RESUMES", 3)
    agent = ScriptedAgent(
        [[DROP], [refused(503)], [CopperEvent(EventKind.TEXT, "Half"), DROP], failed_attempt()]
    )
    events, _messages = await run_graph(agent, monkeypatch, tmp_path)

    assert len(agent.inputs) == 4
    (error,) = [e for e in events if e["type"] == "copper.error"]
    message = error["data"]["message"]
    assert message.startswith(
        "CopperPilot ran into an error. (the hosted turn failed after 300 s on "
        "gemini-4-argon; the service sent no further detail.) [attempt 4; earlier attempts: "
    )
    assert "1 connection: Chat socket closed before a final response (close code 1011" in message
    assert "2 server: " in message and "503" in message
    assert "3 connection: " in message
    assert error["data"]["code"] == "HOSTED_TURN_FAILED"


@pytest.mark.asyncio
async def test_single_attempt_failure_has_no_history(monkeypatch, tmp_path) -> None:
    agent = ScriptedAgent([[ProtocolError("Request invalid.", code="chat_request_invalid")]])
    events, _messages = await run_graph(agent, monkeypatch, tmp_path)
    (error,) = [e for e in events if e["type"] == "copper.error"]
    assert error["data"]["message"] == "Request invalid."


@pytest.mark.asyncio
async def test_content_policy_block_is_not_retried(monkeypatch, tmp_path) -> None:
    blocked = {**FAILED_FINAL, "tos_blocked": True}
    agent = ScriptedAgent([[CopperEvent(EventKind.FINAL, blocked)], failed_attempt()])
    events, _messages = await run_graph(agent, monkeypatch, tmp_path)

    assert len(agent.inputs) == 1
    (error,) = [e for e in events if e["type"] == "copper.error"]
    assert error["data"]["message"] == (
        "CopperPilot ran into an error. (blocked by the hosted content policy.)"
    )
    assert error["data"]["retryable"] is False


@pytest.mark.asyncio
async def test_failed_final_is_not_held_back_by_a_running_background_process(
    monkeypatch, tmp_path
) -> None:
    # A failed final retries (and finally fails) at once instead of first
    # waiting for a runaway background shell, which is then killed.
    manager = BackgroundProcessManager()
    started = await run_shell(
        py("import time; time.sleep(60)"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.05,
    )
    assert started["background"] is True
    agent = ScriptedAgent(
        [failed_attempt() for _ in range(MAX_TURN_ATTEMPTS)],
        tool_broker=SimpleNamespace(background=manager),
    )
    events, _messages = await asyncio.wait_for(run_graph(agent, monkeypatch, tmp_path), 10)

    assert len(agent.inputs) == MAX_TURN_ATTEMPTS
    assert not [e for e in events if e.get("title") == "background_processes_waiting"]
    assert [e for e in events if e["type"] == "copper.error"]
    assert not manager.has_running()


# -------------------------------------------------------------- background


@pytest.mark.asyncio
async def test_run_shell_reports_exit_code_like_the_native_tool(tmp_path) -> None:
    manager = BackgroundProcessManager()
    ok = await run_shell(py("print('hi')"), tmp_path, manager=manager)
    assert ok == {"result": "hi", "exit_code": 0}
    failed = await run_shell(py("import sys; sys.exit(7)"), tmp_path, manager=manager)
    assert failed["exit_code"] == 7
    assert "Exit code: 7" in failed["result"]
    assert (await run_shell("   ", tmp_path, manager=manager))["error"]


@pytest.mark.asyncio
async def test_run_shell_kill_on_timeout(tmp_path) -> None:
    manager = BackgroundProcessManager()
    result = await run_shell(
        py("import time; print('tick', flush=True); time.sleep(5)"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.3,
        kill_on_timeout=True,
    )
    assert result["error"] == "Command timed out"
    assert result["timed_out"] is True
    assert result["result"] == "tick"
    assert not manager.has_running()


@pytest.mark.asyncio
async def test_run_shell_backgrounds_and_manager_waits_or_kills(tmp_path) -> None:
    manager = BackgroundProcessManager()
    result = await run_shell(
        py("import time; print('start', flush=True); time.sleep(0.4); print('end')"),
        tmp_path,
        manager=manager,
        foreground_seconds=0.1,
    )
    assert result["background"] is True
    assert "running in the background" in result["result"]
    assert "start" in result["result"]
    assert manager.has_running()
    finished = await manager.wait_all()
    assert finished[0]["status"] == "completed"
    assert finished[0]["exit_code"] == 0
    assert finished[0]["output"] == "start\nend"
    assert manager.drain() == finished
    assert manager.processes() == []

    result = await run_shell(
        py("import time; time.sleep(10)"), tmp_path, manager=manager, foreground_seconds=0.05
    )
    assert manager.has_running()
    await manager.kill_all()
    assert not manager.has_running()
    assert manager.processes() == []


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell job control")
@pytest.mark.asyncio
async def test_run_shell_returns_while_a_started_server_keeps_running(tmp_path) -> None:
    # `server &`: the shell exits at once, the server keeps the output pipe.
    server = tmp_path / "server.py"
    server.write_text(
        "import pathlib, sys, time\n"
        "print('ready', flush=True)\n"
        "while not pathlib.Path('stop').exists():\n"
        "    print('x' * 1000, flush=True)\n"
        "    time.sleep(0.001)\n"
        "pathlib.Path(sys.argv[1]).touch()\n"
    )
    manager = BackgroundProcessManager()
    try:
        result = await asyncio.wait_for(
            run_shell(f'"{PY}" server.py first & echo started', tmp_path, manager=manager), 15
        )
        assert result["exit_code"] == 0
        assert "started" in result["result"]
        assert "still running" in result["result"]
        assert not manager.has_running()

        # The same once the shell has moved to the background.
        result = await run_shell(
            f'"{PY}" server.py second & sleep 0.5',
            tmp_path,
            manager=manager,
            foreground_seconds=0.05,
        )
        assert result["background"] is True
        finished = await asyncio.wait_for(manager.wait_all(), 15)
        assert finished[0]["status"] == "completed"
        assert "ready" in finished[0]["output"]
    finally:
        (tmp_path / "stop").touch()
    # The servers were still able to write, and end by themselves.
    for name in ("first", "second"):
        for _ in range(300):
            if (tmp_path / name).exists():
                break
            await asyncio.sleep(0.05)
        assert (tmp_path / name).exists()


@pytest.mark.asyncio
async def test_run_shell_caps_output(tmp_path) -> None:
    manager = BackgroundProcessManager()
    result = await run_shell(py("print('x' * 1000)"), tmp_path, manager=manager, output_limit=10)
    assert result["error"] == OUTPUT_LIMIT_ERROR
    assert result["result"] == "x" * 10


@pytest.mark.asyncio
async def test_broker_execute_uses_the_background_contract(tmp_path) -> None:
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.YOLO)
    broker.foreground_seconds = 0.1
    result = await broker.execute(
        ToolRequest(
            tool_call_id="bg",
            tool_name="bash",
            arguments={"command": py("import time; time.sleep(5)"), "description": "wait"},
        )
    )
    assert result["background"] is True
    assert broker.background.has_running()
    await broker.cancel_all()
    assert not broker.background.has_running()

    killed = await broker.execute(
        ToolRequest(
            tool_call_id="kill",
            tool_name="bash",
            arguments={"command": py("import time; time.sleep(5)"), "kill_on_timeout": True},
            timeout_ms=100,
        )
    )
    assert killed["timed_out"] is True


def test_shell_environment_appends_the_cli_scripts_dir(monkeypatch, tmp_path) -> None:
    scripts = tmp_path / "venv-bin"
    scripts.mkdir()
    monkeypatch.setattr(copper_background, "tool_scripts_dirs", lambda: [str(scripts)])
    user_path = os.pathsep.join(["/usr/local/bin", "/usr/bin"])
    env = copper_background.shell_environment({"PATH": user_path, "HOME": "/h"})
    # Appended, so the user's python/pip/kicad keep precedence.
    assert env["PATH"] == os.pathsep.join([user_path, str(scripts)])
    assert env["HOME"] == "/h"
    again = copper_background.shell_environment(env)
    assert again["PATH"].count(str(scripts)) == 1


def test_tool_scripts_dirs_include_the_running_environment() -> None:
    assert os.path.dirname(sys.executable) in copper_background.tool_scripts_dirs()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script fixture")
async def test_agent_shell_finds_console_scripts_installed_with_the_cli(
    monkeypatch, tmp_path
) -> None:
    """pipx/uv tool installs only expose `copper-pilot`; dependency CLIs must still run."""
    scripts = tmp_path / "tool-venv" / "bin"
    scripts.mkdir(parents=True)
    tool = scripts / "fake-easyeda2kicad"
    tool.write_text("#!/bin/sh\necho imported $1\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setattr(copper_background, "tool_scripts_dirs", lambda: [str(scripts)])
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.YOLO)
    result = await broker.execute(
        ToolRequest(
            tool_call_id="call-1",
            tool_name="execute",
            arguments={"command": "fake-easyeda2kicad --lcsc_id=C2040"},
        )
    )
    assert result == {"result": "imported --lcsc_id=C2040", "exit_code": 0}
