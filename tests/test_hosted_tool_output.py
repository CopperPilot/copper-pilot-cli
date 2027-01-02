"""Tools that run at CopperPilot put their output into the same text as the answer.

Wherever a person, or another agent, reads the answer, that output is not in it: it is shown
like the output of any other tool, in a live turn and in a chat that is opened again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_acp_sessions import hosted, until  # noqa: F401 - a fixture
from test_hosted_text import LINE, panel
from test_resume_protocol import Socket, frame, install

from copper_pilot_cli import copper_mcp
from copper_pilot_cli.copper_app import CopperPilotApp
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.copper_main import _headless
from copper_pilot_cli.copper_protocol import HostedChatClient
from copper_pilot_cli.copper_widgets import MAX_WIDGET_TEXT, AssistantMessage, ToolCallMessage
from copper_pilot_cli.hosted_text import event_as_shown, render
from copper_pilot_cli.langchain import CopperPilotAgent

READ = panel("Read R4 — 1K", "<pre>{&quot;reference&quot;: &quot;R4&quot;}</pre>")
ERC = panel("ERC Report", "<p>No ERC data available</p>")
DRC = panel("DRC Report", "<table><tr><th>Type</th></tr><tr><td>clearance</td></tr></table>")
ERROR = panel("Error", "The model is busy.")
ANSWER = "Updated `R4` to **1K** in <b>both</b> files. R4 &lt; 2K."
SOURCE = f"I will change R4.\n\n{READ}{LINE}{ERC}{DRC}{ERC}{ANSWER}"
SHOWN = "I will change R4.\n\nUpdated `R4` to **1K** in **both** files. R4 {} 2K."
OUTPUT = [
    ("Read R4 — 1K", '```\n{"reference": "R4"}\n```'),
    ("ERC Report", "No ERC data available"),
    ("DRC Report", "| Type |\n| --- |\n| clearance |"),
    ("ERC Report", "No ERC data available"),
]
RAW = ("No ERC data", "clearance", '"reference"', "ERC Report", "Checking", "<details")


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, hosted: Any) -> Any:  # noqa: F811
    """Plays these frames: what came while it was working, then the whole response."""
    del hosted
    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)

    def play(source: str = SOURCE, previews: tuple[str, ...] = (READ, ERC, LINE)) -> None:
        frames = [frame(status_update=text) for text in previews]
        install(monkeypatch, Socket([*frames, frame("final", response=source, success=True)]))

    return play


def cards(app: CopperPilotApp) -> list[tuple[str, str]]:
    tools = list(app.query(ToolCallMessage))
    assert all(tool.status == "success" for tool in tools)
    return [(tool._label(), tool.output) for tool in tools]


async def test_the_terminal_app_live_and_opened_again(tmp_path: Path, service: Any) -> None:
    service()
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        seen = []
        for again in (False, True):
            app = CopperPilotApp(runtime, agent.tool_broker, tmp_path, "chat")
            async with asyncio.timeout(20), app.run_test(size=(100, 40)):
                if not again:
                    await app._submit("change R4 to 1K")
                    await until(lambda app=app: app._turn_task is None)
                await until(lambda app=app: len(app.query(AssistantMessage)) == 1)
                answer = app.query_one(AssistantMessage).content
                assert answer == SHOWN.format("&lt;")
                assert app._last_assistant_content == SHOWN.format("<"), "what /copy takes"
                seen.append(sorted(cards(app)))
        assert seen[0] == seen[1] == sorted(OUTPUT)


async def test_the_answer_is_not_pushed_out_by_a_big_report(tmp_path: Path, service: Any) -> None:
    big = panel("DRC Report", "<p>" + "violation " * 40_000 + "</p>")
    service(big + big + "Done: " + "y" * 1_000, ())
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        app = CopperPilotApp(runtime, agent.tool_broker, tmp_path, "chat")
        async with asyncio.timeout(20), app.run_test(size=(100, 40)):
            await app._submit("check it")
            await until(lambda: app._turn_task is None)
            assert app.query_one(AssistantMessage).content == "Done: " + "y" * 1_000
            sizes = [len(output) for _, output in cards(app)]
            assert len(sizes) == 2 and all(1_000 < n < MAX_WIDGET_TEXT + 100 for n in sizes)


async def test_an_error_of_the_service_stays_in_the_answer(tmp_path: Path, service: Any) -> None:
    service(ERC + ERROR, ())
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        app = CopperPilotApp(runtime, agent.tool_broker, tmp_path, "chat")
        async with asyncio.timeout(20), app.run_test(size=(100, 40)):
            await app._submit("check it")
            await until(lambda: app._turn_task is None)
            assert app.query_one(AssistantMessage).content == "Error\n\nThe model is busy."
            assert cards(app) == [OUTPUT[1]]


@pytest.mark.parametrize("form", ["text", "quiet", "json", "whole text", "whole json"])
async def test_headless(
    tmp_path: Path, service: Any, capsys: pytest.CaptureFixture[str], form: str
) -> None:
    service()
    args = argparse.Namespace(
        json="json" in form, quiet=form == "quiet", no_stream="whole" in form, mode="agent"
    )
    args.__dict__ |= dict.fromkeys(("effort", "model", "agent", "agent_model"))
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        assert await _headless(runtime, tmp_path, "chat", "change R4 to 1K", args) == 0
    printed = capsys.readouterr().out
    shown = SHOWN.format("<")
    if not args.json:
        if form == "text":  # the titles say what was done
            printed = printed.replace("\nRead R4 — 1K\n", "", 1).replace("\nERC Report\n", "", 1)
            printed = printed.replace("\nChecking *_N & /A\n", "", 1)
        assert " ".join(printed.split()) == " ".join(shown.split())
        return
    if args.no_stream:
        document = json.loads(printed)
        assert document["messages"] == [{"role": "assistant", "content": shown}]
        lines = [{**item, "type": item["type"][7:]} for item in document["events"]]
    else:
        lines = [json.loads(item) for item in printed.splitlines()]
    (text,) = [item for item in lines if item["type"] == "text"]
    assert text["data"] == shown
    assert [(item["title"], item["output"]) for item in text["panels"]] == OUTPUT
    assert len({item["id"] for item in text["panels"]}) == 4
    assert all("marks" not in item for item in lines)
    status = [item["data"].strip() for item in lines if item["type"] == "status"]
    assert "ERC Report\n\nNo ERC data available" in status, "as before"


async def test_another_agent_gets_the_answer(tmp_path: Path, service: Any) -> None:
    service()
    result = await copper_mcp.handle_ask(message="change R4 to 1K", workspace=str(tmp_path))
    assert result["text"] == SHOWN.format("<")
    assert not any(raw in json.dumps(result) for raw in RAW)


async def test_tool_output_alone_is_no_answer(tmp_path: Path, service: Any) -> None:
    service(ERC, ())
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        for again in (False, True):
            app = CopperPilotApp(runtime, agent.tool_broker, tmp_path, "chat")
            async with asyncio.timeout(20), app.run_test(size=(100, 40)):
                if not again:
                    await app._submit("check it")
                    await until(lambda app=app: app._turn_task is None)
                await until(lambda app=app: len(app.query(ToolCallMessage)) == 1)
                assert cards(app) == [OUTPUT[1]] and not app.query(AssistantMessage)


def test_a_status_is_its_line_and_the_titles() -> None:
    text, marks = render(LINE + ERC + "Now R4.")
    event = {
        "type": "copper.status",
        "data": text,
        "marks": [[mark.start, mark.end, mark.title, mark.key] for mark in marks],
    }
    assert event_as_shown(event) == "Checking *_N & /A\nERC Report\nNow R4."
