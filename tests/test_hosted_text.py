"""The answer comes through as it was written, and the output of hosted tools apart from it.

``fixtures/hosted_frames.json`` holds frames the service sent for "What does this board do?"
on an open ESP32-S3 board, with two of its eleven tool panels.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from acp.helpers import text_block
from test_acp_sessions import connect, hosted, say  # noqa: F401 - a fixture

from copper_pilot_cli.agents.handoff import historical_messages
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.copper_main import json_event
from copper_pilot_cli.copper_protocol import HostedChatClient, marked_text, sanitize_status
from copper_pilot_cli.hosted_text import Mark, answer_of, as_marks, panels

FRAMES = json.loads((Path(__file__).parent / "fixtures/hosted_frames.json").read_text("utf-8"))
ANSWER = "".join(
    frame["chat_response"]["status_update"] for frame in FRAMES[3:-1]
)  # as it was streamed
LINE = '\n<p class="tool-call" style="font-size: 0.8em; color: grey;">Checking *_N &amp; /A</p>\n'


def panel(title: str, body: str) -> str:
    return (
        "\n<details class='tool-call'><summary class='tool-call' style='font-size: 0.8em; "
        f"color: grey;'>{title}</summary>\n{body}</details>\n"
    )


MARKDOWN = [
    "This is a **2-layer** board with *_N nets, `/USB_D+` and ~{RESET}.",
    "Nets /USB_D+, /USB_D-, Net-(U1-~{RESET}), *_N, **_P, D[0..7] & <NC> stay.",
    "# Title\n\n- a\n  - b\n\n    still b\n\n1. one\n2. two\n\n\nEnd",
    "| Net | Pins |\n|---|---|\n| `SDA` | U1.3<br>U2.4 |\n| *_N | 5 * 3 |",
    'Code:\n\n```html\n<div class="x">\n    <b>*bold*</b>\n</div>\n```\n\nDone.',
    "~~~c\n#include <stdio.h>\nstd::vector<b> x; // <b>\n~~~\n\nand `<p>x</p>` in a line",
    "- item\n\n  ```\n  <pre>*</pre>\n  ```\n- next",
    "Fill <project> and List<i> in; x < 5 and y > 3, 2 * 3 * 4, a&amp;b",
    "An open fence:\n```python\nprint('<b>*</b>')\n",
]


@pytest.mark.parametrize("text", MARKDOWN)
@pytest.mark.parametrize("before", ["", LINE, panel("Net List", "<p><b>5</b> nets</p>")])
def test_markdown_comes_through_unchanged(text: str, before: str) -> None:
    shown, marks = marked_text(before + text)
    assert answer_of(shown, marks) == text.strip()
    assert shown.endswith(text.strip())
    after, marks = marked_text(text + before)
    assert answer_of(after, marks) == text.strip()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("<b>Reading</b> U1", "**Reading** U1"),
        ("V<sub>CC</sub> is <b>5 V</b>, *_N is not", "VCC is **5 V**, *_N is not"),
        ("one<br>two", "one  \ntwo"),
        ("a\n<p>x <i>y</i></p>\nb", "a\n\nx *y*\n\nb"),
        ("<ul><li>a</li><li>b</li></ul>", "* a\n* b"),
        ("<div><div>in</div></div> out", "in\n\nout"),
        ("<script>steal()</script>fine", "fine"),
        ("<div>a<script>steal()</script></div>fine", "a\n\nfine"),
        ('<a href="https://x.test/a_b">site</a>', "[site](https://x.test/a_b)"),
        ("<p>&#27;[31mred&#7;</p>", "red"),
    ],
)
def test_html_is_still_converted(source: str, expected: str) -> None:
    got = sanitize_status(source)
    assert "\n".join(line.strip() for line in got.split("\n")) == "\n".join(
        line.strip() for line in expected.split("\n")
    )


def test_panels_and_status_lines_are_marked() -> None:
    nested = panel("Read U1 — A&B", "<details><summary>more</summary>*_N</details> tail")
    text, marks = marked_text("First.\n" + LINE + nested + "\nSecond **b**.")
    assert [mark.title for mark in marks] == [None, "Read U1 — A&B"]
    assert text[marks[0].start : marks[0].end] == "Checking *_N & /A"
    ((title, output),) = panels(text, marks)
    assert title == "Read U1 — A&B" and output.startswith("more") and output.endswith("tail")
    assert answer_of(text, marks) == "First.\n\nSecond **b**."


def test_a_failure_of_the_service_stays_in_the_answer() -> None:
    text, marks = marked_text(panel("Error", "The model did not answer."))
    assert marks == () and text.split() == "Error The model did not answer.".split()


def test_an_open_panel_hides_nothing() -> None:
    text, marks = marked_text("<details class='tool-call'><summary>x</summary>**a** and more")
    assert marks == () and text.endswith("**a** and more")


def test_marks_follow_a_text_that_was_cut() -> None:
    text, marks = marked_text(panel("A", "x" * 50) + panel("B", "y" * 500), 200)
    assert len(text.encode()) <= 200 and [mark.title for mark in marks] == ["A", "B"]
    assert marks[-1].end == len(text) and answer_of(text, marks) == ""
    text, marks = marked_text(panel("A", "x" * 50) + panel("B", "y" * 500), 40)
    assert [mark.title for mark in marks] == ["A"]


@pytest.mark.parametrize(
    "odd", [None, "x", [[0, 99, "t"]], [[2, 1, "t"]], [[0, 2, 5]], [[0]], [["0", 1, None]], {}]
)
def test_odd_marks_in_a_saved_chat_are_left_out(odd: Any) -> None:
    assert as_marks(odd, 10) == ()
    assert as_marks([[0, 4, None], [2, 6, "t"]], 10) == (Mark(0, 4),), "no overlaps"


# ----------------------------------------------------------- the recorded turn


class Socket:
    """Plays the recorded frames."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.frames = iter(FRAMES)

    async def __aenter__(self) -> Socket:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return

    async def send(self, _value: str) -> None:
        return

    async def recv(self) -> str:
        return json.dumps(next(self.frames))


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch, hosted: Any) -> None:  # noqa: F811
    del hosted
    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", Socket)


def texts(updates: list[Any], kind: str) -> list[str]:
    return [item.content.text for item in updates if item.session_update == kind]


@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.usefixtures("recorded")
async def test_an_acp_client_gets_the_answer_and_a_tool_call_per_panel(
    tmp_path: Path, opt_in: bool
) -> None:
    agent = await connect(opt_in=opt_in)
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.prompt(session, [text_block("What does this board do?")])
    live = list(agent.conn.updates)  # ty: ignore[unresolved-attribute]
    agent.conn.updates.clear()  # ty: ignore[unresolved-attribute]
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    for updates in (live, agent.conn.updates):  # ty: ignore[unresolved-attribute]
        assert texts(updates, "agent_message_chunk") == [ANSWER]
        calls = [item for item in updates if item.session_update == "tool_call"]
        assert [item.title for item in calls] == ["Net List", "Read D3 — BLUE"]
        assert len({item.tool_call_id for item in calls}) == 2
        for item in calls:
            assert item.status == "completed" and item.tool_call_id.startswith("panel-")
            assert 100 < len(item.content[0].content.text) <= 4_020
        assert calls[0].content[0].content.text.startswith("**Summary:** 47 nets")
        assert calls[1].content[0].content.text.startswith('```\n{\n  "reference": "D3"')
    thoughts = texts(live, "agent_thought_chunk")
    assert thoughts[0] == "Thinking" and max(map(len, thoughts)) < 200


@pytest.mark.usefixtures("recorded")
async def test_the_history_and_the_terminal_keep_everything(tmp_path: Path) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.prompt(session, [text_block("What does this board do?")])
    made = agent._new_agent(agent.sessions[session], agent._require_credential())
    async with create_copper_graph(made) as runtime:
        config = runtime.config(session, tmp_path)
        saved = (await runtime.aget_state(config)).values["messages"]
        events = [
            data
            async for _, mode, data in runtime.astream({"messages": [("user", "Again")]}, config)
            if mode == "custom"
        ]
    full = sanitize_status(FRAMES[-1]["chat_response"]["response"], 1 << 20)
    assert saved[-1].content == full and full.endswith(ANSWER)
    assert '"reference": "D3"' in full and "**Summary:** 47 nets" in full
    (text,) = [data for data in events if data["type"] == "copper.text"]
    assert text["data"] == full, "printed by -n and the terminal app"
    assert all("marks" not in json_event(data) for data in events)
    # Another agent is told what was written; tool output was never meant to be in it.
    assert historical_messages(saved, prose_only=True)[-1].text == ANSWER
    assert historical_messages(saved)[-1].text == full
