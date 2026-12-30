"""Exercise a real stdio process, including config options and session reuse."""

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from copper_pilot_cli.agents import AgentSelection, Provider, selection_from_state
from copper_pilot_cli.agents.acp_driver import AcpSession, acp_action, acp_models, acp_status
from copper_pilot_cli.agents.approval import AgentAction
from copper_pilot_cli.agents.session import TurnContext
from copper_pilot_cli.copper_chrome import approval_heading
from copper_pilot_cli.copper_protocol import CopperMode, EventKind
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest, LocalToolBroker

FAKE = Path(__file__).parent / "fakes" / "fake_acp_agent.py"


async def test_local_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = tmp_path / "test peer.py"
    peer.write_text("""
import sys,json
def send(**fields): print(json.dumps(dict(jsonrpc="2.0",**fields)),flush=True)
turn=0
for line in sys.stdin:
    msg=json.loads(line)
    assert msg['jsonrpc']=='2.0'
    method=msg['method']
    p=msg['params']
    result={}
    if method=='initialize': result={'protocolVersion':1}
    if method=='session/new':
        tools=p['mcpServers']
        result={'sessionId':'s','configOptions':[{'id':'model','options':[
            {'value':'org/m:1','name':'One'}]}]}
    if method=='session/set_config_option': model=p['value']
    if method=='session/prompt':
        assert model=='org/m:1' and tools[0]['name']=='copperpilot'
        assert 'private-guide' not in str(p)
        turn+=1
        send(method='session/update',params={'sessionId':'s','update':{
            'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':str(turn)}}})
        result={'stopReason':'end_turn'}
    send(id=msg['id'],result=result)
""")
    monkeypatch.setenv("COPPER_PILOT_ACP_COMMAND", json.dumps([sys.executable, str(peer)]))
    models = await acp_models(Provider.ACP)
    selection = AgentSelection(provider=Provider.ACP, model=models[0].id)
    assert selection_from_state("acp", selection.options()) == selection
    broker = LocalToolBroker(tmp_path)
    proxy = AsyncMock(guide="private-guide")
    session = AcpSession(selection, workspace=tmp_path, proxy=proxy, broker=lambda: broker)
    try:
        for turn in ("1", "2"):
            ctx = TurnContext(tmp_path, broker, CopperMode.AGENT, "thread", turn)
            events = [e async for e in session.run_turn("hi", ctx)]
            assert [e.data for e in events if e.kind == EventKind.TEXT] == [turn]
        proxy.start.assert_awaited_once()
    finally:
        await session.aclose()


def test_invalid_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPPER_PILOT_ACP_COMMAND", "oops")
    assert not acp_status(Provider.ACP).installed


class Approver:
    """Stands in for the TUI's approval menu and records what it was asked."""

    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.requests: list[ApprovalRequest] = []
        self.open = self.most_open = 0

    async def __call__(self, request: ApprovalRequest) -> bool:
        self.requests.append(request)
        self.open += 1
        self.most_open = max(self.most_open, self.open)
        await asyncio.sleep(0.01)
        self.open -= 1
        return self.answer

    @property
    def asked(self) -> list[str]:
        return [request.tool_call_id for request in self.requests]


@pytest.fixture
def acp_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """One turn against tests/fakes/fake_acp_agent.py; returns its answer per permission request."""
    monkeypatch.setenv("COPPER_PILOT_ACP_COMMAND", json.dumps([sys.executable, str(FAKE)]))

    async def run(
        calls: list[dict[str, Any]],
        broker: LocalToolBroker,
        mode: CopperMode = CopperMode.AGENT,
        on_start: Callable[[AcpSession], Awaitable[None]] | None = None,
    ) -> list[str]:
        selection = AgentSelection(provider=Provider.ACP)
        session = AcpSession(
            selection, workspace=tmp_path, proxy=AsyncMock(), broker=lambda: broker
        )
        try:
            if on_start is not None:
                await on_start(session)
            ctx = TurnContext(tmp_path, broker, mode, "thread", "turn")
            events = [e async for e in session.run_turn(json.dumps(calls), ctx)]
        finally:
            await session.aclose()
        return json.loads("".join(e.data for e in events if e.kind == EventKind.TEXT))

    return run


def tool_calls(workspace: Path) -> list[dict[str, Any]]:
    """In-workspace edit, shell and read, web, an unknown kind, and an edit outside."""
    return [
        {
            "toolCallId": "edit",
            "kind": "edit",
            "title": "Edit board.kicad_pcb",
            "locations": [{"path": str(workspace / "board.kicad_pcb")}],
        },
        {"toolCallId": "execute", "kind": "execute", "rawInput": {"command": "make erc"}},
        {"toolCallId": "read", "kind": "read", "locations": [{"path": str(workspace / "a.sch")}]},
        {"toolCallId": "fetch", "kind": "fetch", "rawInput": {"url": "https://example.com"}},
        {"toolCallId": "unknown", "kind": "other", "title": "custom_tool"},
        {
            "toolCallId": "outside",
            "kind": "edit",
            "locations": [{"path": str(workspace.parent / "outside.txt")}],
        },
    ]


def check(
    calls: list[dict[str, Any]], answers: list[str], approver: Approver, expected: str
) -> None:
    """``expected`` per call: allow / reject without a prompt, or ask (prompted, approved)."""
    wanted = expected.split()
    assert answers == ["allow" if want == "ask" else want for want in wanted]
    asked = {call["toolCallId"] for call, want in zip(calls, wanted, strict=True) if want == "ask"}
    assert set(approver.asked) == asked
    assert approver.most_open <= 1  # one prompt at a time


@pytest.mark.parametrize(
    ("approval", "tui", "expected"),
    [
        (ApprovalMode.MANUAL, True, "ask ask allow allow ask ask"),
        (ApprovalMode.AUTO, True, "allow allow allow allow ask ask"),
        (ApprovalMode.YOLO, True, "allow allow allow allow allow allow"),
        (ApprovalMode.MANUAL, False, "reject reject allow allow reject reject"),
        (ApprovalMode.AUTO, False, "allow allow allow allow reject reject"),
        (ApprovalMode.YOLO, False, "allow allow allow allow allow allow"),
    ],
)
async def test_permission_follows_approval_mode(
    acp_agent, tmp_path: Path, approval: ApprovalMode, tui: bool, expected: str
) -> None:
    approver = Approver()
    broker = LocalToolBroker(tmp_path, mode=approval, approve=approver if tui else None)
    calls = tool_calls(tmp_path)
    check(calls, await acp_agent(calls, broker), approver, expected)


@pytest.mark.parametrize(
    ("normal", "dangerous", "expected"),
    [
        (True, False, "allow ask ask ask"),
        (False, False, "ask ask ask ask"),
        (False, True, "ask allow allow allow"),
        (True, True, "allow allow allow allow"),
    ],
)
async def test_auto_follows_the_shell_settings(
    acp_agent, tmp_path: Path, normal: bool, dangerous: bool, expected: str
) -> None:
    approver = Approver()
    broker = LocalToolBroker(
        tmp_path,
        mode=ApprovalMode.AUTO,
        approve=approver,
        always_allow_shell_commands=normal,
        always_allow_dangerous_shell_commands=dangerous,
    )
    calls = [
        {"toolCallId": "normal", "kind": "execute", "rawInput": {"command": "make erc"}},
        {"toolCallId": "dangerous", "kind": "execute", "rawInput": {"command": "rm -rf build"}},
        {"toolCallId": "home", "kind": "execute", "rawInput": {"command": "cat ~/.ssh/config"}},
        tool_calls(tmp_path)[-1],
    ]
    check(calls, await acp_agent(calls, broker), approver, expected)
    requests = {request.tool_call_id: request for request in approver.requests}
    if "home" in requests:
        assert requests["home"].outside_workspace == "touches ~/.ssh/config"


async def test_prompt_shows_the_classified_request(acp_agent, tmp_path: Path) -> None:
    approver = Approver()
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL, approve=approver)
    await acp_agent(tool_calls(tmp_path), broker)
    requests = {request.tool_call_id: request for request in approver.requests}

    def heading(request: ApprovalRequest) -> str:
        return approval_heading(request.tool_name, request.arguments.get("file_path"))

    edit = requests["edit"]
    assert heading(edit) == f"Apply edit to {tmp_path / 'board.kicad_pcb'}?"
    assert edit.canonical_name == "edit_file"
    assert edit.reason == "Edit board.kicad_pcb"
    assert edit.outside_workspace is None
    assert heading(requests["execute"]) == "Run command?"
    assert requests["execute"].arguments == {"command": "make erc"}
    assert heading(requests["unknown"]) == "Allow custom_tool?"
    outside = requests["outside"]
    assert outside.outside_workspace == f"writes {tmp_path.parent / 'outside.txt'}"
    assert outside.reason == f"Outside the workspace: {outside.outside_workspace}"


@pytest.mark.parametrize("mode", [CopperMode.ASK, CopperMode.PLAN])
async def test_ask_and_plan_mode_only_allow_reads_and_web(
    acp_agent, tmp_path: Path, mode: CopperMode
) -> None:
    approver = Approver()
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.YOLO, approve=approver)
    search = {"kind": "search", "rawInput": {"pattern": "R1"}}  # the whole project
    answers = await acp_agent([*tool_calls(tmp_path), search], broker, mode)
    assert answers == ["reject", "reject", "allow", "allow", "reject", "reject", "allow"]
    assert not approver.requests


async def test_refusal_selects_the_agents_reject_option(acp_agent, tmp_path: Path) -> None:
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL, approve=Approver(answer=False))
    allow = {"optionId": "allow", "name": "Allow", "kind": "allow_once"}
    never = {"optionId": "never", "name": "Never", "kind": "reject_always"}
    once = {"optionId": "no", "name": "No", "kind": "reject_once"}
    edit = {"kind": "edit", "locations": [{"path": str(tmp_path / "a.txt")}]}
    options = [[allow, never, once], [allow, never], [allow]]
    answers = await acp_agent([{**edit, "options": choice} for choice in options], broker)
    # ACP's "cancelled" means the whole turn was cancelled; only used with no reject option.
    assert answers == ["no", "never", "cancelled"]


async def test_interrupt_answers_pending_requests_cancelled(acp_agent, tmp_path: Path) -> None:
    sessions: list[AcpSession] = []
    prompts: list[ApprovalRequest] = []

    async def keep(session: AcpSession) -> None:
        sessions.append(session)

    async def approve(request: ApprovalRequest) -> bool:
        prompts.append(request)
        await asyncio.sleep(0.05)  # the prompt is open; the other requests queue behind it
        await sessions[0].interrupt()  # the user presses Esc during the first prompt
        return False

    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL, approve=approve)
    edit = {"kind": "edit", "locations": [{"path": str(tmp_path / "a.txt")}]}
    answers = await acp_agent([edit, edit, edit], broker, on_start=keep)
    assert len(prompts) == 1
    assert answers == ["cancelled", "cancelled", "cancelled"]


async def test_request_after_interrupt_is_cancelled_without_a_prompt(tmp_path: Path) -> None:
    approver = Approver()
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.YOLO, approve=approver)
    selection = AgentSelection(provider=Provider.ACP)
    session = AcpSession(selection, workspace=tmp_path, proxy=AsyncMock(), broker=lambda: broker)
    session.context = TurnContext(tmp_path, broker, CopperMode.AGENT, "thread", "turn")
    await session.interrupt()
    params = {
        "toolCall": {"toolCallId": "late", "kind": "read"},
        "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
    }
    # Even an action YOLO allows is answered "cancelled" once the turn is interrupted.
    answer = await session.permission("session/request_permission", params)
    assert answer == {"outcome": {"outcome": "cancelled"}}
    assert not approver.requests


async def test_queued_request_of_an_ended_turn_shows_no_prompt(tmp_path: Path) -> None:
    release = asyncio.Event()
    prompts: list[str] = []

    async def approve(request: ApprovalRequest) -> bool:
        prompts.append(request.tool_call_id)
        await release.wait()
        return True

    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL, approve=approve)
    selection = AgentSelection(provider=Provider.ACP)
    session = AcpSession(selection, workspace=tmp_path, proxy=AsyncMock(), broker=lambda: broker)
    session.context = TurnContext(tmp_path, broker, CopperMode.AGENT, "thread", "turn-1")

    def request(call_id: str) -> Any:
        params = {
            "toolCall": {"toolCallId": call_id, "kind": "edit", "locations": [{"path": "a"}]},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
        }
        return asyncio.create_task(session.permission("session/request_permission", params))

    first, queued = request("first"), request("queued")
    await asyncio.sleep(0.01)  # "first" is prompting, "queued" waits for the lock
    # That turn ends and the next starts (with a clear interrupt flag) before the user answers.
    session.context = TurnContext(tmp_path, broker, CopperMode.AGENT, "thread", "turn-2")
    release.set()
    cancelled = {"outcome": {"outcome": "cancelled"}}
    assert await first == cancelled
    assert await queued == cancelled
    assert prompts == ["first"]


async def test_next_turn_is_not_cancelled(acp_agent, tmp_path: Path) -> None:
    approver = Approver()
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.MANUAL, approve=approver)
    calls = tool_calls(tmp_path)
    # An interrupt before the turn starts (the last turn's Esc) must not cancel it.
    answers = await acp_agent(calls, broker, on_start=AcpSession.interrupt)
    check(calls, answers, approver, "ask ask allow allow ask ask")


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ({"kind": "execute", "rawInput": {"command": ["make", "erc"]}}, ("execute", "make erc")),
        ({"kind": "execute", "title": "make erc"}, ("other", None)),
        ({"kind": "execute", "rawInput": {"command": {"x": 1}}}, ("other", None)),
        ({"kind": "execute", "rawInput": {"command": "  "}}, ("other", None)),
        ({"kind": "execute", "rawInput": {"command": []}}, ("other", None)),
        ({"kind": "execute", "rawInput": {"command": ["make", {"x": 1}]}}, ("other", None)),
        ({"kind": "execute", "rawInput": {"command": [None]}}, ("other", None)),
        ({"kind": "execute", "rawInput": {"command": ["rm", 5]}}, ("other", None)),
        ({"kind": "search", "rawInput": {"pattern": "R1"}}, ("read", None)),
        ({"kind": "read", "locations": [], "rawInput": {"path": None}}, ("read", None)),
        ({"kind": "edit", "rawInput": {"oldString": "a"}}, ("other", None)),
        ({"kind": "read", "locations": [{"line": 3}]}, ("other", None)),
        ({"kind": "read", "locations": [{"path": "a"}, {}]}, ("other", None)),
        ({"kind": "read", "locations": "a"}, ("other", None)),
        ({"kind": "read", "locations": {}}, ("other", None)),
        ({"kind": "read", "locations": ""}, ("other", None)),
        ({"kind": "read", "locations": False}, ("other", None)),
        ({"kind": "read", "locations": None}, ("read", None)),
        ({"kind": "read", "rawInput": "/etc/shadow"}, ("other", None)),
        ({"kind": "edit", "locations": [{"path": "a"}], "rawInput": ["/x"]}, ("other", None)),
        ({"kind": "edit", "locations": [{"path": 5}]}, ("other", None)),
        ({"kind": "edit", "rawInput": {"filePath": "a.txt"}}, ("edit", "a.txt")),
        ({"kind": "edit", "locations": [{"path": "a"}, {"path": "../b"}]}, ("edit", "../b")),
        (
            {"kind": "edit", "locations": [{"path": "a"}], "rawInput": {"filePath": "../b"}},
            ("edit", "../b"),
        ),
        ({"kind": "move", "locations": [{"path": "a"}, {"path": "/x"}]}, ("other", None)),
        ({"kind": "fetch"}, ("free", None)),
        ({"kind": ["edit"]}, ("other", None)),
        ({}, ("other", None)),
    ],
)
def test_acp_action_asks_when_it_cannot_classify(
    tmp_path: Path, call: dict[str, Any], expected: tuple
) -> None:
    assert acp_action(call, tmp_path) == AgentAction(*expected)
