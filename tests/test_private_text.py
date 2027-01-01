"""CopperPilot's instructions stay out of updates, sessions.db and handoffs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from byo_fakes import tools_server
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_byo_runtime import FakeSession

from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.agents.handoff import build_handoff
from copper_pilot_cli.agents.private_text import (
    NOT_SHOWN,
    PrivateText,
    returns_instructions,
    scrub_result_text,
)
from copper_pilot_cli.agents.runtime import AgentSessions
from copper_pilot_cli.agents.session import subagent_event, tool_request_event, tool_result_event
from copper_pilot_cli.copper_acp import CopperAcpAgent, replay_updates
from copper_pilot_cli.copper_config import AGENT_USAGE_REPORTS_ENV, agent_usage_reports
from copper_pilot_cli.copper_protocol import CopperEvent, CopperMode, EventKind
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker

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
