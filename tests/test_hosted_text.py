"""The answer comes through as it was written, and the output of hosted tools apart from it.

``fixtures/hosted_frames.json`` holds frames the service sent for "What does this board do?"
on an open ESP32-S3 board, with two of its eleven tool panels.
"""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any

import pytest
from acp.helpers import text_block
from test_acp_providers import connect as opted_in
from test_acp_sessions import connect, hosted, until  # noqa: F401 - a fixture

from copper_pilot_cli.agents.handoff import historical_messages
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.copper_main import json_event
from copper_pilot_cli.copper_protocol import HostedChatClient, sanitize_status
from copper_pilot_cli.hosted_text import (
    HostedText,
    Mark,
    answer_of,
    as_marks,
    message_marks,
    panels,
    render,
    shifted,
    status_lines,
)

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
    "Example: `<p class='tool-call'>U1</p>` and <p class=\"tool-call\">U2</p>",
    'Use:\n\n```html\n<p class="tool-call">~{RESET} *_N R<1k</p>\n```\n\nEnd.',
    "Example:\n\n    <b>*_N</b>\n    <style>R<1k</style>",
    "Net | Pins\n---|---\n~{RESET} | A<br>B",
    "<details><summary>More</summary>\n\n**x**\n</details>\n\n`/USB_D+`\n~~striked~~",
]


@pytest.mark.parametrize("text", MARKDOWN)
@pytest.mark.parametrize("before", ["", LINE, panel("Net List", "<p><b>5</b> nets</p>")])
def test_the_answer_comes_through_unchanged(text: str, before: str) -> None:
    shown, marks = render(before + text)
    assert answer_of(shown, marks) == text.strip()
    assert shown.endswith(text.strip())
    after, marks = render(text + before)
    assert answer_of(after, marks) == text.strip()


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_the_exact_markup_in_a_code_block_is_an_example(fence: str) -> None:
    example = f"Like this:\n\n{fence}html{LINE}{panel('T', 'b')}{fence}\n\nEnd."
    assert render(example) == (example, ())
    # The code was cut off: what follows is the service's own again.
    text, marks = render(f"{fence}py\nx = 1\n{panel('T', 'b')}and on")
    assert [title for _key, title, _output in panels(text, marks)] == ["T"]
    assert answer_of(text, marks) == f"{fence}py\nx = 1\n\nand on"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("<b>Reading</b> U1", "**Reading** U1"),
        ("one<br>two *_N", "one  \ntwo *_N"),
        ("<script>steal()</script>fine", "fine"),
        ("<p>&#27;[31mred&#7;</p>", "red"),
    ],
)
def test_the_html_of_a_status_is_still_converted(source: str, expected: str) -> None:
    assert sanitize_status(source) == expected


def test_panels_and_status_lines_are_marked() -> None:
    nested = panel("Read U1 — A&amp;B", "<details><summary>more</summary>*_N</details> tail")
    text, marks = render("First.\n" + LINE + nested + "\nSecond **b**.")
    assert [mark.title for mark in marks] == [None, "Read U1 — A&B"]
    assert list(status_lines(text, marks)) == ["Checking *_N & /A"]
    ((_key, title, output),) = panels(text, marks)
    assert title == "Read U1 — A&B" and output.startswith("more") and output.endswith("tail")
    assert answer_of(text, marks) == "First.\n\nSecond **b**."


def test_what_is_for_the_user_stays_in_the_answer() -> None:
    text, marks = render(panel("Error", "The model did not answer."))
    assert marks == () and text == "Error\n\nThe model did not answer."
    picture = (
        '<div style="text-align: center; padding: 10px;">\n  <img src="data:image/png;base64,'
        'AAAA" style="x" alt="Generated Schematic" />\n</div>'
    )
    text, marks = render(f"Here:{picture}{LINE}Done.")
    assert answer_of(text, marks).split("\n\n") == [
        "Here:",
        "![Generated Schematic](data:image/png;base64,AAAA)",
        "Done.",
    ]


def test_the_answer_and_the_panels_have_their_own_budget() -> None:
    answer = "x" * 900_000 + "END"
    text, marks = render(panel("Big", "y" * 1_050_000) + panel("Next", "z") + answer)
    assert answer_of(text, marks) == answer
    (_, first, output), (_, second, left) = panels(text, marks)
    assert (first, second, left) == ("Big", "Next", "")
    assert output.endswith("[truncated]") and len(output) <= 1_048_600
    text, marks = render("x" * 1_050_000 + panel("After", "z"))
    assert answer_of(text, marks).endswith("x\n[truncated]") and marks[0].title == "After"


@pytest.mark.parametrize("seed", range(40))
def test_any_pieces_give_the_same_text(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311
    blocks = [LINE, panel("A", "<p>1</p>"), panel("A", "<p>1</p>"), panel("B & C", "```\n*")]
    parts = [rng.choice([*MARKDOWN, *blocks]) + rng.choice(["", "\n", "\n\n"]) for _ in range(6)]
    source = "".join(parts)
    whole = render(source)
    for _ in range(10):
        pieces = HostedText()
        text, marks = "", ()
        cuts = [0, *sorted(rng.choices(range(len(source) + 1), k=rng.randint(0, 25)))]
        for start, end in zip(cuts, [*cuts[1:], len(source)], strict=True):
            more, found = pieces.feed(source[start:end], final=end == len(source))
            marks += shifted(found, len(text))
            text += more
        if cuts[-1] == len(source):
            more, found = pieces.feed("", final=True)
            marks, text = marks + shifted(found, len(text)), text + more
        assert (text, marks) == whole


@pytest.mark.parametrize(
    "odd",
    [
        *(None, "x", {}, [[0, 99, "t", ""]], [[2, 1, "t", ""]], [[0, 2, 5, ""]], [[0]]),
        *([["0", 1, None, ""]], [[0, 1, None]], [[0, 1, "t", None]]),
    ],
)
def test_odd_marks_in_a_saved_chat_are_left_out(odd: Any) -> None:
    assert as_marks(odd, 10) == ()
    assert as_marks([[0, 4, None, ""], [2, 6, "t", "k"]], 10) == (Mark(0, 4),), "no overlaps"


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
    agent = await (opted_in("events") if opt_in else connect(opt_in=False))
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.prompt(session, [text_block("What does this board do?")])
    live = list(agent.conn.updates)  # ty: ignore[unresolved-attribute]
    agent.conn.updates.clear()  # ty: ignore[unresolved-attribute]
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    ids: list[list[str]] = []
    for updates in (live, agent.conn.updates):  # ty: ignore[unresolved-attribute]
        assert texts(updates, "agent_message_chunk") == [ANSWER]
        calls = [item for item in updates if item.session_update == "tool_call"]
        assert [item.title for item in calls] == ["Net List", "Read D3 — BLUE"]
        ids.append([item.tool_call_id for item in calls])
        for item in calls:
            assert item.status == "completed" and item.tool_call_id.startswith("panel-")
            assert 100 < len(item.content[0].content.text) <= 4_020
        assert calls[0].content[0].content.text.startswith("**Summary:** 47 nets")
        assert calls[1].content[0].content.text.startswith('```\n{\n  "reference": "D3"')
    assert ids[0] == ids[1] and len(set(ids[0])) == 2
    first, *preview = [
        item.content.text
        if item.session_update == "agent_thought_chunk"
        else item.field_meta["copperpilot"]["event"]
        for item in live
        if item.session_update == "agent_thought_chunk"
        or (item.session_update == "session_info_update" and "event" in str(item.field_meta))
    ]
    if opt_in:
        assert (first["type"], first["title"]) == ("status", "Thinking")
        assert {item["type"] for item in preview} == {"answer_preview"}
        preview = [item["text"] for item in preview]
    else:
        assert first == "Thinking"
    assert len(preview) > 5 and "".join(preview) == ANSWER, "every space is there"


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
    full = render(FRAMES[-1]["chat_response"]["response"])[0]
    assert saved[-1].content == full and full.endswith(ANSWER)
    assert '"reference": "D3"' in full and "**Summary:** 47 nets" in full
    (text,) = [data for data in events if data["type"] == "copper.text"]
    assert text["data"] == full, "printed by -n and the terminal app"
    assert all(not {"marks", "preview"} & json_event(data).keys() for data in events)
    # Another agent is told what was written; tool output was never meant to be in it.
    assert historical_messages(saved, prose_only=True)[-1].text == ANSWER
    assert historical_messages(saved)[-1].text == full


# ------------------------------------------------- live = stored = replayed


RESPONSE = FRAMES[-1]["chat_response"]["response"]
RAW = ("<details", "</summary>", "tool-call", '"reference": "D3"', "47 nets", "yyyy")


class View:
    """What a client shows after these updates."""

    def __init__(self) -> None:
        self.answer, self.thoughts = "", ""
        self.panels: dict[str, tuple[Any, Any]] = {}

    def add(self, updates: list[Any]) -> View:
        for item in updates:
            kind = item.session_update
            if kind in {"tool_call", "tool_call_update"}:
                if item.tool_call_id.startswith("panel-"):
                    content = item.content[0].content.text if item.content else None
                    self.panels[item.tool_call_id] = (item.title, content)
            elif kind == "agent_message_chunk":
                self.answer += item.content.text
            elif kind == "agent_thought_chunk":
                self.thoughts += item.content.text
        return self


def cut(rng: random.Random, text: str, most: int) -> list[str]:
    cuts = sorted({0, *rng.choices(range(1, len(text)), k=rng.randint(0, most)), len(text)})
    return [text[start:end] for start, end in zip(cuts, cuts[1:], strict=False)]


def status(text: str) -> dict[str, Any]:
    return {"type": "event", "chat_response": {"status_update": text}}


def response(text: str, *, final: bool = False) -> dict[str, Any]:
    fields = {"response": text, "is_final": final, "success": True}
    return {"type": "final" if final else "event", "chat_response": fields}


def tool_requests(*names: str) -> dict[str, Any]:
    calls = [
        {"tool_call_id": name, "tool_name": "read_file", "arguments": {"file_path": name}}
        for name in names
    ]
    return {"type": "event", "chat_response": {"tool_requests": calls}}


@pytest.mark.parametrize("case", ["split", "big", "parallel", "cancelled", "restarted"])
@pytest.mark.parametrize("seed", range(6))
async def test_live_is_stored_is_replayed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hosted: Any,  # noqa: F811
    case: str,
    seed: int,  # noqa: F811
) -> None:
    del hosted
    rng = random.Random(f"{case}-{seed}")  # noqa: S311
    answer = ANSWER + "\n\n" + rng.choice(MARKDOWN).rstrip()
    source = RESPONSE + "\n\n" + answer[len(ANSWER) + 2 :]
    names = ["Net List", "Read D3 — BLUE"]
    if case == "big":
        source = panel("Big", "y" * 1_050_000) + source
        names.insert(0, "Big")
    frames = [status(text) for text in cut(rng, source, 30)]
    parts = [response(text) for text in cut(rng, source, 4)]
    parts[-1] = response(parts[-1]["chat_response"]["response"], final=True)
    later: list[dict[str, Any]] = []
    stop = asyncio.Event()
    first_part = ""
    if case == "parallel":
        at = rng.randrange(len(parts))
        frames += [*parts[:at], tool_requests("a.md", "b.md"), *parts[at:]]
    elif case in {"cancelled", "restarted"}:
        # The first attempt ends after some of the response; the second has the rest. What a
        # panel in two halves was is lost with the connection, so cut behind the panels.
        # So are line breaks there.
        begins = source.index("This is a")
        at = begins + rng.choice(
            [n for n in range(1, len(ANSWER)) if "\n" not in ANSWER[n - 1 : n + 1]]
        )
        first_part = source[begins:at]
        frames += [response(text) for text in cut(rng, source[:at], 3)]
        later = [response(source[at:], final=True)]
    else:
        frames += parts

    class Script(Socket):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            self.frames = iter(frames)

        async def recv(self) -> str:
            frame = next(self.frames, None)
            if frame is None:
                stop.set()
                await asyncio.Event().wait()
            return json.dumps(frame)

    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", Script)
    agent = await connect(opt_in=False)
    conn: Any = agent.conn
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    turn = asyncio.create_task(agent.prompt(session, [text_block("What does this board do?")]))
    if later:
        await asyncio.wait_for(stop.wait(), 10)
        await until(lambda: View().add(conn.updates).answer == first_part)
        if case == "cancelled":
            await agent.cancel(session)
            await turn
        else:  # the program died: nothing was closed
            turn.cancel()
            await asyncio.wait({turn})
        frames = later
        live = View().add(conn.updates)
        if case == "restarted":
            agent = await connect(opt_in=False)
            await agent.load_session(cwd=str(tmp_path), session_id=session)
            conn = agent.conn
        conn.updates.clear()
        await agent.prompt(session, [text_block("/resume")])
        live.add(conn.updates)
    else:
        await turn
        live = View().add(conn.updates)
    conn.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    replayed = View().add(conn.updates)
    made = agent._new_agent(agent.sessions[session], agent._require_credential())
    async with create_copper_graph(made) as runtime:
        saved = (await runtime.aget_state(runtime.config(session, tmp_path))).values["messages"]
    stored = [(str(m.content), message_marks(m)) for m in saved if m.type == "ai"]
    assert live.answer == replayed.answer == answer
    assert "".join(answer_of(*message) for message in stored) == answer
    assert live.panels == replayed.panels
    assert [title for title, _content in live.panels.values()] == names
    assert [title for message in stored for _, title, _ in panels(*message)] == names
    for raw in RAW:
        assert raw in answer or raw not in live.answer + live.thoughts, raw
