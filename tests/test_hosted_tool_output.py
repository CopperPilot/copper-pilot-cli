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
from acp.helpers import text_block
from acp_fakes import CREDENTIAL
from test_acp_sessions import connect, hosted, until  # noqa: F401 - a fixture
from test_hosted_text import LINE, View, panel, tool_requests
from test_resume_protocol import Socket, frame, install
from websockets.exceptions import ConnectionClosedError

from copper_pilot_cli import copper_mcp
from copper_pilot_cli.copper_app import CopperPilotApp
from copper_pilot_cli.copper_graph import HeadlessResumePolicy, create_copper_graph
from copper_pilot_cli.copper_main import _headless
from copper_pilot_cli.copper_protocol import CopperEffort, HostedChatClient
from copper_pilot_cli.copper_widgets import MAX_WIDGET_TEXT, AssistantMessage, ToolCallMessage
from copper_pilot_cli.hosted_text import answer_of, event_as_shown, render
from copper_pilot_cli.langchain import CopperPilotAgent
from copper_pilot_cli.validate.reviewer import HostedTurnRunner, ReviewTurn, make_broker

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
            # Two came only with the response; each is printed once.
            lines = ["Read R4 — 1K", "ERC Report", "Checking *_N & /A", "DRC Report", "ERC Report"]
            titles = "".join(f"\n{line}\n" for line in lines)
            assert printed.startswith(titles)
            printed = printed.removeprefix(titles)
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


@pytest.mark.parametrize("form", ["text", "whole text", "quiet", "quiet whole text", "json"])
async def test_headless_without_an_answer(
    tmp_path: Path, service: Any, capsys: pytest.CaptureFixture[str], form: str
) -> None:
    service(ERC + DRC, ())
    args = argparse.Namespace(
        json=form == "json", quiet="quiet" in form, no_stream="whole" in form, mode="agent"
    )
    args.__dict__ |= dict.fromkeys(("effort", "model", "agent", "agent_model"))
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        assert await _headless(runtime, tmp_path, "chat", "check it", args) == 0
    printed = capsys.readouterr().out
    if form == "json":
        (line,) = [item for item in map(json.loads, printed.splitlines()) if item["type"] == "text"]
        assert line["data"] == "" and len(line["panels"]) == 2
    else:
        expected = [] if args.quiet else ["ERC Report", "DRC Report"]
        assert [line for line in printed.splitlines() if line] == expected


async def test_another_agent_without_an_answer(tmp_path: Path, service: Any) -> None:
    service(ERC + DRC, ())
    result = await copper_mcp.handle_ask(message="check it", workspace=str(tmp_path))
    assert result["text"] == "ERC Report\nDRC Report"


async def test_a_reviewer_reply_is_the_answer(tmp_path: Path, service: Any) -> None:
    verdict = '```json\n{"findings": [], "summary": "R4 &lt; 2K"}\n```'
    service(panel("Read R4 — 1K", '<pre>{"findings": [1]}</pre>') + verdict)
    turn = ReviewTurn(tmp_path, "check", "chat", CopperEffort.BALANCED, make_broker(tmp_path), "r4")
    assert (await HostedTurnRunner(CREDENTIAL)(turn)).text == verdict


# The service ends a turn with an error, without what its tools had sent; or it has text of its own.
@pytest.mark.parametrize("response", [ERROR, ANSWER, ERC + ANSWER, READ + ANSWER, ""])
async def test_what_came_only_while_it_was_working(
    tmp_path: Path, service: Any, response: str
) -> None:
    service(response, (READ, ERC, LINE))
    agent = CopperPilotAgent(tmp_path, conversation_id="chat")
    async with create_copper_graph(agent) as runtime:
        seen = []
        for again in (False, True):
            app = CopperPilotApp(runtime, agent.tool_broker, tmp_path, "chat")
            async with asyncio.timeout(20), app.run_test(size=(100, 40)):
                if not again:
                    await app._submit("change R4 to 1K")
                    await until(lambda app=app: app._turn_task is None)
                await until(lambda app=app: len(app.query(ToolCallMessage)) == 2)
                answers = [item.content for item in app.query(AssistantMessage)]
                seen.append((cards(app), answers, app._last_assistant_content))
        assert seen[0] == seen[1]
        assert seen[0][0] == OUTPUT[:2] and len(seen[0][1]) == bool(response)
        saved = (await runtime.aget_state(runtime.config("chat", tmp_path))).values["messages"]
    assert saved[-1].content == render(response)[0], "the model is not told"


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


@pytest.mark.parametrize("ending", ["whole", "failed", "resumed"])
async def test_an_acp_client_gets_them_again_in_the_same_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Any, ending: str
) -> None:
    service()
    previews = [frame(status_update=text) for text in (READ, ERC, LINE)]
    whole = frame("final", response=READ + DRC + ANSWER, success=True)
    lost = ConnectionClosedError(None, None)
    install(monkeypatch, Socket([*previews, whole if ending == "whole" else lost]))
    monkeypatch.setattr(
        "copper_pilot_cli.copper_acp.headless_resume_policy",
        lambda: HeadlessResumePolicy(max_total_resumes=0),
    )
    agent = await connect(opt_in=False)
    conn: Any = agent.conn
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await asyncio.wait_for(agent.prompt(session, [text_block("change R4 to 1K")]), 15)
    if ending == "resumed":
        install(monkeypatch, Socket([previews[0], whole]))
        await asyncio.wait_for(agent.prompt(session, [text_block("/resume")]), 15)
    live = View().add(conn.updates)
    conn.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    replayed = View().add(conn.updates)
    # The CLI's own note about the failure is only shown live.
    assert replayed.answer == ("" if ending == "failed" else answer_of(*render(ANSWER)))
    assert live.answer.endswith(replayed.answer)
    assert [*live.panels.items()] == [*replayed.panels.items()]
    expected = OUTPUT[:2] if ending == "failed" else OUTPUT[:3]
    assert [*replayed.panels.values()] == expected
    calls = [item for item in conn.updates if item.session_update == "tool_call"]
    assert len(calls) == len(expected), "each once"


# A file is read here in between. The service repeats in its answer what it did not send as a
# part of it before.
@pytest.mark.parametrize(
    ("before", "answer"),
    [
        ((), ANSWER),
        ((), ERC + READ + DRC + ANSWER),
        ((frame(response=READ),), ANSWER),
        ((frame(response=READ),), DRC + ANSWER),
    ],
)
async def test_the_order_around_a_local_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Any, before: Any, answer: str
) -> None:
    service()
    call = json.dumps(tool_requests("a.md"))
    previews = [frame(status_update=text) for text in (ERC, READ)]
    later = [frame(status_update=DRC), frame("final", response=answer, success=True)]
    install(monkeypatch, Socket([*previews, *before, call, *later]))
    (tmp_path / "a.md").write_text("R4", encoding="utf-8")
    agent = await connect(opt_in=False)
    conn: Any = agent.conn
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await asyncio.wait_for(agent.prompt(session, [text_block("change R4 to 1K")]), 15)
    live = list(conn.updates)
    conn.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session)

    def order(updates: list[Any]) -> list[str]:
        calls = [item for item in updates if item.session_update == "tool_call"]
        return list(dict.fromkeys(item.tool_call_id for item in calls))

    assert order(live) == order(conn.updates) and order(live)[2] == "a.md"
    made = agent._new_agent(agent.sessions[session], agent._require_credential())
    async with create_copper_graph(made) as runtime:
        app = CopperPilotApp(runtime, made.tool_broker, tmp_path, session)
        async with asyncio.timeout(20), app.run_test(size=(100, 40)):
            await until(lambda: len(app.query(AssistantMessage)) == 1)
            labels = [label for label, _ in cards(app)]
    assert [labels[0], labels[1], labels[3]] == ["ERC Report", "Read R4 — 1K", "DRC Report"]
    assert "a.md" in labels[2] and len(labels) == 4
