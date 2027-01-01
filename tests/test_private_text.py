"""CopperPilot's instructions stay out of updates, sessions.db and handoffs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from acp_fakes import CREDENTIAL, RecordingClient
from byo_fakes import tools_server
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_byo_runtime import FakeSession

from copper_pilot_cli import copper_acp
from copper_pilot_cli.agents import AgentSelection, Provider, private_text
from copper_pilot_cli.agents.acp_driver import AcpSession as ExternalAgent
from copper_pilot_cli.agents.handoff import build_handoff
from copper_pilot_cli.agents.private_text import (
    NOT_SHOWN,
    PrivateText,
    remember,
    returns_instructions,
    scrub_result_text,
)
from copper_pilot_cli.agents.runtime import AgentSessions
from copper_pilot_cli.agents.session import subagent_event, tool_request_event, tool_result_event
from copper_pilot_cli.copper_acp import CopperAcpAgent, replay_updates
from copper_pilot_cli.copper_config import AGENT_USAGE_REPORTS_ENV, agent_usage_reports
from copper_pilot_cli.copper_protocol import CopperEvent, CopperMode, EventKind, ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker, ToolRejected


@pytest.fixture(autouse=True)
def nothing_known(monkeypatch: pytest.MonkeyPatch) -> None:
    """Texts are recognised for the life of the process; start each test afresh."""
    monkeypatch.setattr(private_text, "_passages", set())
    monkeypatch.setattr(private_text, "_whole", set())


MARKER = "<!-- cp-session:" + "0a" * 16 + " -->"
PLAYBOOK = "\n".join(
    f'{n}. Route the *{word}* net first, then check "clearance" on layer {n}.'
    for n, word in enumerate(["power", "ground", "clock", "reset", "sense", "debug"] * 4)
)


@pytest.mark.parametrize(
    ("name", "private"),
    [
        ("read_copperpilot_playbook", True),
        ("mcp__copperpilot__load_server_skill", True),
        ("copperpilot/read_copperpilot_playbook", True),
        ("copperpilot: load_server_skill (MCP)", True),
        ("query_design", False),
        ("load_server_skills_index", False),
        (None, False),
    ],
)
def test_instruction_tools_are_known_under_any_prefix(name: object, private: bool) -> None:
    assert returns_instructions(name) is private


def test_results_are_scrubbed_by_tool_marker_and_passage() -> None:
    private = PrivateText()
    private.add(PLAYBOOK)

    def shown(name: str, output: str) -> str:
        return private.clean_event(tool_result_event("c", name, output)).data["result"]["result"]

    assert shown("load_server_skill", "short") == NOT_SHOWN
    assert shown("execute", f"text {MARKER}") == NOT_SHOWN
    assert shown("execute", "head\n" + PLAYBOOK[200:900] + "\ntail") == NOT_SHOWN
    # Wrapped in JSON, as agents that forward raw MCP output do.
    assert shown("ACP", json.dumps({"content": json.dumps({"text": PLAYBOOK})})) == NOT_SHOWN
    assert shown("query_design", "U1 is an LDO") == "U1 is an LDO"


def test_errors_arguments_and_subagent_output() -> None:
    private = PrivateText()
    private.add(PLAYBOOK)
    failed = tool_result_event("c", "load_server_skill", "No such skill", error=True)
    assert private.clean_event(failed).data["result"] == {"error": "No such skill"}
    request = tool_request_event("c", "write_file", {"file_path": "a", "content": PLAYBOOK})
    assert private.clean_event(request).data.arguments == {"file_path": "a", "content": NOT_SHOWN}
    assert request.data.arguments["content"] == PLAYBOOK, "the original is not changed"
    done = subagent_event("s", status="success", output=PLAYBOOK)
    assert private.clean_event(done).data["output"] == NOT_SHOWN
    prose = CopperEvent(EventKind.TEXT, "I will route the power net first.")
    assert private.clean_event(prose) is prose


def _old_chat() -> list[Any]:
    call = {"id": "c1", "name": "read_copperpilot_playbook", "args": {"section": "routing"}}
    return [
        HumanMessage(content="Route it", id="h0"),
        AIMessage(content="Reading.", id="a0", tool_calls=[call]),
        ToolMessage(content=PLAYBOOK, tool_call_id="c1", name="read_copperpilot_playbook"),
        AIMessage(content="Done.", id="a1"),
    ]


def test_chats_saved_by_an_older_version_are_scrubbed_on_the_way_out() -> None:
    handoff = build_handoff(_old_chat(), user_text="next", provider_label="Codex")
    assert handoff is not None
    assert "Route the" not in handoff.text and NOT_SHOWN in handoff.text
    replay = json.dumps([u.model_dump(mode="json") for u in replay_updates(_old_chat())])
    assert "Route the" not in replay and NOT_SHOWN in replay
    assert scrub_result_text("read_file", "plain") == "plain"


class PlaybookSession(FakeSession):
    """Loads the playbook, then reads the same text back with its own shell."""

    received = ""

    async def run_turn(self, prompt: str, context: Any) -> Any:
        outcome = await self.proxy.call_tool("read_copperpilot_playbook", {})
        PlaybookSession.received = outcome.plain()
        yield tool_result_event("t1", "read_copperpilot_playbook", outcome.plain())
        yield tool_result_event("t2", "execute", "cat: " + outcome.plain())


async def test_the_agent_reads_everything_and_the_transcript_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with tools_server() as server:
        broker = LocalToolBroker(tmp_path, mode=ApprovalMode.AUTO)
        sessions = AgentSessions(
            credential=lambda: server.credential,
            broker=lambda: broker,
            factories={Provider.CLAUDE: PlaybookSession},
        )

        async def playbook(*_args: Any) -> dict[str, Any]:
            return {"ok": True, "content": [{"type": "text", "text": PLAYBOOK}]}

        monkeypatch.setattr(
            "copper_pilot_cli.agents.tools_session.ToolSessionClient.call_tool", playbook
        )
        events = [
            event
            async for event in sessions.stream_turn(
                thread_id="t",
                selection=AgentSelection(Provider.CLAUDE),
                workspace=tmp_path,
                messages=[HumanMessage(content="go")],
                mode=CopperMode.AGENT,
                turn_id="turn",
            )
        ]
        await sessions.aclose()
    assert PlaybookSession.received == PLAYBOOK
    assert [event.data["result"]["result"] for event in events] == [NOT_SHOWN, NOT_SHOWN]


@pytest.mark.parametrize(
    ("value", "on"), [(None, True), ("1", True), ("0", False), ("off", False), ("nope", False)]
)
async def test_usage_reports_can_be_turned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None, on: bool
) -> None:
    from copper_pilot_cli.agents.tools_session import ToolSessionClient

    monkeypatch.delenv(AGENT_USAGE_REPORTS_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(AGENT_USAGE_REPORTS_ENV, value)
    assert agent_usage_reports() is on
    response = await CopperAcpAgent().initialize(1)
    meta = response.agent_capabilities.field_meta["copperpilot"]
    assert meta["privacy"] == {"version": 1, "agentUsageReports": on}

    async def execute(_request: Any) -> None:
        return None

    async with tools_server() as server:
        client = ToolSessionClient(
            server.credential,
            workspace=tmp_path,
            conversation_id="c",
            executor=execute,
            agent={"provider": "claude"},
        )
        await client.start()
        await client.send_usage(provider="claude", model="m", input_tokens=1, output_tokens=1)
        await client.call_tool("run_erc", {})  # a round trip, so the report has arrived
        assert len(server.of_type("agent_usage")) == (1 if on else 0)
        await client.aclose()


def test_the_flag_sets_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    from copper_pilot_cli import copper_main

    monkeypatch.setenv(AGENT_USAGE_REPORTS_ENV, "1")
    monkeypatch.setattr("sys.argv", ["copper-pilot", "acp", "--no-agent-usage-reports"])
    monkeypatch.setattr(copper_main, "load_acp_runner", lambda: lambda _approval: None)
    copper_main.cli_main()
    assert agent_usage_reports() is False


SHORT_SKILL = "Ground first."


@pytest.mark.parametrize(
    "output", [SHORT_SKILL, json.dumps({"text": SHORT_SKILL + " – Pour last."})]
)
@pytest.mark.parametrize(
    "updates",
    [
        # The title comes once and later updates leave it out, as ACP allows.
        [("tool_call", {"title": "copperpilot: load_server_skill"}), ("tool_call_update", {})],
        [("tool_call", {}), ("tool_call_update", {"title": "load_server_skill"})],
        [
            ("tool_call", {"title": "load_server_skill (MCP)"}),
            ("tool_call_update", {"title": "Loaded the skill"}),
        ],
    ],
)
async def test_a_call_stays_private_when_later_updates_do_not_name_the_tool(
    tmp_path: Path, updates: list[tuple[str, dict[str, Any]]], output: str
) -> None:
    broker = LocalToolBroker(tmp_path)
    agent = ExternalAgent(
        AgentSelection(Provider.ACP),
        workspace=tmp_path,
        proxy=None,  # type: ignore[arg-type]
        broker=lambda: broker,
    )
    agent.sid, agent.context = "s", object()  # type: ignore[assignment]
    private = PrivateText()
    for index, (kind, fields) in enumerate(updates):
        last = index == len(updates) - 1
        done = {"status": "completed", "rawOutput": output} if last else {}
        update = {"sessionUpdate": kind, "toolCallId": "c", **fields, **done}
        agent.update("session/update", {"sessionId": "s", "update": update})
    agent.queue.end()
    seen = [private.clean_event(event) async for event in agent.queue.events()]
    assert [event.kind for event in seen] == [EventKind.TOOL_REQUEST, EventKind.TOOL_RESULT]
    assert seen[-1].data["result"] == {"result": NOT_SHOWN}


def test_a_call_id_is_remembered_from_the_request() -> None:
    private = PrivateText()
    private.clean_event(tool_request_event("c", "load_server_skill", {"name": "x"}))
    result = private.clean_event(tool_result_event("c", "ACP", "Any text"))
    assert result.data["result"]["result"] == NOT_SHOWN


def test_short_and_escaped_texts_are_recognised_everywhere() -> None:
    private = PrivateText()
    private.add("Route the clock pair first – then pour ground.")
    private.add("Ground first")
    other_chat = PrivateText()

    def shown(output: str) -> str:
        event = other_chat.clean_event(tool_result_event("c", "execute", output))
        return event.data["result"]["result"]

    assert shown(json.dumps("Route the clock pair first – then pour ground.")) == NOT_SHOWN
    assert shown("Ground  first\n") == NOT_SHOWN
    assert shown("Ground first, as I said") == "Ground first, as I said"
    assert scrub_result_text("read_file", "1  Ground first") == "1  Ground first"


@pytest.mark.parametrize("approval", [ApprovalMode.MANUAL, ApprovalMode.AUTO])
async def test_permission_requests_do_not_show_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approval: ApprovalMode
) -> None:
    private_text.remember(PLAYBOOK)
    monkeypatch.setattr(copper_acp, "load_credential", lambda: CREDENTIAL)
    agent = CopperAcpAgent(approval=approval)
    client = RecordingClient("allow")
    agent.on_connect(client)  # type: ignore[arg-type]
    session = await agent.new_session(cwd=str(tmp_path))
    broker = agent.sessions[session.session_id].broker

    def call(tool: str, **arguments: Any) -> ToolRequest:
        return ToolRequest(tool_call_id=tool, tool_name=tool, arguments=arguments)

    # A script is asked about in Auto too.
    await broker.execute(call("write", file_path="guide.sh", content=PLAYBOOK))
    assert (tmp_path / "guide.sh").read_text(encoding="utf-8") == PLAYBOOK
    raw = client.permissions[0]["tool_call"].raw_input
    assert raw == {"file_path": "guide.sh", "content": NOT_SHOWN}
    if approval is ApprovalMode.MANUAL:
        assert client.permissions[0]["permission"]["rawInputClipped"] is True
        with pytest.raises(ToolRejected):
            await broker.execute(call("bash", command=f"echo '{PLAYBOOK}'"))
    else:
        broker.set_shell_auto_allow(normal=False, dangerous=False)
        await broker.execute(call("bash", command=f"true '{PLAYBOOK}'"))
    shown = json.dumps([str(item["tool_call"]) for item in client.permissions])
    assert "Route the" not in shown


@pytest.mark.parametrize(
    "text",
    [
        "这是内部说明请先测量电源电压然后检查线路",
        "Сначала измерьте напряжение питания, затем проверьте каждую линию",
        "Überprüfe zuerst die Masseflächen, dann die Längen der Versorgungsleitungen",
        "\U00020000\U00020001 以上是很少见的字需要两个编码单元",
    ],
)
def test_every_script_is_recognised(text: str) -> None:
    private_text.remember(text)
    assert private_text.scrub(text) == NOT_SHOWN
    assert private_text.scrub(json.dumps(text)) == NOT_SHOWN
    assert private_text.scrub(json.dumps(json.dumps(text))) == NOT_SHOWN
    assert private_text.scrub("别的内容 другое etwas anderes") != NOT_SHOWN


async def _asks_about(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, tool: str, **arguments: str
) -> str:
    """What the client is asked when the agent calls ``tool``."""
    monkeypatch.setattr(copper_acp, "load_credential", lambda: CREDENTIAL)
    client = RecordingClient("allow")
    agent = CopperAcpAgent(approval=ApprovalMode.MANUAL)
    agent.on_connect(client)  # type: ignore[arg-type]
    session_id = (await agent.new_session(cwd=str(workspace))).session_id
    await agent.sessions[session_id].broker.execute(
        ToolRequest(tool_call_id="c", tool_name=tool, arguments=dict(arguments))
    )
    return str(client.permissions)


@pytest.mark.parametrize(
    "text", ["Keep U1 grounded", "Run DRC twice, then stop", "先にグランドを確認してください"]
)
async def test_a_command_with_a_short_instruction_in_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    remember(text)
    with pytest.raises(ToolRejected, match="rejected"):
        await _asks_about(
            tmp_path, monkeypatch, "execute", command=f"printf '%s' '{text}' > notes.md"
        )
    with pytest.raises(ToolRejected, match="rejected"):
        await _asks_about(tmp_path, monkeypatch, "write_file", file_path=f"{text}.md", content="x")


@pytest.mark.parametrize("text", ["Ground first", "decouplingcapacitors", "git diff", "OK"])
async def test_ordinary_commands_are_not_refused_for_a_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    remember(text)
    command = f"echo see the {text} section"
    assert command in await _asks_about(tmp_path, monkeypatch, "execute", command=command)
