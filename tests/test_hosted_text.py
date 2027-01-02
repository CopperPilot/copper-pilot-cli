"""The answer comes through as it was written, and the output of hosted tools apart from it.

``fixtures/hosted_frames.json`` holds frames the service sent for "What does this board do?"
on an open ESP32-S3 board, with two of its eleven tool panels.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from acp import RequestError
from acp.helpers import text_block
from test_acp_providers import connect as opted_in
from test_acp_sessions import connect, hosted, until  # noqa: F401 - a fixture
from websockets.exceptions import ConnectionClosedError

from copper_pilot_cli.agents.handoff import historical_messages
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.copper_main import json_event
from copper_pilot_cli.copper_protocol import HostedChatClient, sanitize_status
from copper_pilot_cli.hosted_text import (
    GrowingText,
    HostedText,
    Mark,
    answer_of,
    as_marks,
    as_shown,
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
    "<b>Power &amp; ground</b><br>See <a href='https://example.test/ds'>the datasheet</a>",
    "Pins:\n<table><tr><th>Pin</th><th>Net</th></tr><tr><td>7</td><td>VBUS</td></tr></table>\nEnd",
    "- a\n- `<b>` and ``a ` <br>`` and <b>`<b>`\nnext</b> line",
    "1. one\n\n    <i>two</i>\n\nText\n\n    <i>code</i>\n    <br>\n",
    "[a]: https://x?a=1\n    <b>*code*</b>\n\n- [b]: x 'Title'\n\n      <br>",
]
# What is shown differs from what was written only for simple HTML outside code.
SHOWN = {
    MARKDOWN[14]: "**Power & ground**  \nSee [the datasheet](https://example.test/ds)",
    MARKDOWN[15]: "Pins:\n\n| Pin | Net |\n| --- | --- |\n| 7 | VBUS |\n\nEnd",
    MARKDOWN[16]: "- a\n- `<b>` and ``a ` <br>`` and **`<b>`\nnext** line",
    MARKDOWN[17]: MARKDOWN[17].replace("<i>two</i>", "*two*"),
}


@pytest.mark.parametrize("text", MARKDOWN)
@pytest.mark.parametrize("before", ["", LINE, panel("Net List", "<p><b>5</b> nets</p>")])
def test_the_answer_is_kept_and_shown_as_markdown(text: str, before: str) -> None:
    kept, marks = render(before + text)
    shown = SHOWN.get(text, text).strip()
    assert answer_of(kept, marks) == shown
    assert kept.endswith(text.strip())
    after, marks = render(text + before)
    assert answer_of(after, marks) == shown
    assert after.startswith(text.strip())


@pytest.mark.parametrize(
    ("source", "rendered", "printed"),
    [
        ("R1 &lt; 1k &amp; U1", "R1 &lt; 1k &amp; U1", "R1 < 1k & U1"),
        ("`&lt;` stays, &#937; not, &nope; &amp", *["`&lt;` stays, {} not, &nope; &amp"] * 2),
        ("<b>&lt;b&gt;</b> is a tag", "**&lt;b>** is a tag", "**<b>** is a tag"),
        ("<b>`<b>` and ``&lt;``</b>", *["**`<b>` and ``&lt;``**"] * 2),
        *[
            (row + "a<br>b", *[row + "a b"] * 2)
            for row in ("x | y\n---|---\n1 | ", "> | x | y |\n> |---|---|\n> | 1 | ")
        ],
        ("<b>&amp;lt;</b> and &amp;lt;", "**&amp;lt;** and &amp;lt;", "**&lt;** and &lt;"),
        ('<a href="https://x?a=1&amp;b=2">hi</a>', *["[hi](https://x?a=1&b=2)"] * 2),
        ("[^1]: Note\n    <b>x</b>", *["[^1]: Note\n    **x**"] * 2),
        ("R1\n[a]: https://x\n    <b>x</b>", *["R1\n[a]: https://x\n    **x**"] * 2),
        ("<strong>a</strong> <em>b</em> <i>c</i>", "**a** *b* *c*", "**a** *b* *c*"),
        ("one<br>\ntwo<br/><br />three<br>", "one  \ntwo  \n  \nthree", "one  \ntwo  \n  \nthree"),
        (
            "- pins\n\n  <table><tr><th>A</th></tr><tr><td>1<br>2</td></tr></table> and",
            *["- pins\n\n  | A |\n  | --- |\n  | 1 2 |\n\n   and"] * 2,
        ),
    ],
)
def test_simple_html_outside_code(source: str, rendered: str, printed: str) -> None:
    text, marks = render(source)
    assert text == source
    assert as_shown(text, marks) == rendered.format("&#937;")
    assert as_shown(text, marks, plain=True) == printed.format("Ω")


@pytest.mark.parametrize(
    "text",
    [
        "Use <table> and `</table>`, or <b> and `</b>`.",
        "List<b> and Map<i> are open, <b>x\n\ny</b>",
        "\\<b>x</b> and <script>x</script> and <u>u</u> and <a name='b'>here</a>",
        "<table>\n```html\n<table><tr><td>1</td></tr></table>\n```\n</table>",
        "<pre><b>x</b>\n\n<br></pre> <code><b>y</b></code>",
        "<table><tr>" + "<td colspan=1000></td>" * 50 + "</tr></table>",
        "[a]: https://x?a=1&b=2\n    <b>x</b>",
        "- [a]: https://x 'Title'\n\n      <b>x</b>\n  [b]: x\n      <br>",
        "<table>" * 5_000 + "<tr><td>x" + "</table>" * 5_000,
    ],
)
def test_what_stays_html(text: str) -> None:
    assert answer_of(*render(text)) == text


def test_a_long_answer_of_tags_takes_no_time() -> None:
    for part in ("<b>", "<b>x</b>", "`x ", "<table>", "a<br>", "&lt;", "<a href='"):
        source = part * (1_000_000 // len(part))
        begin = time.monotonic()
        text, marks = render(source)
        assert time.monotonic() - begin < 10 and text.rstrip() == source.rstrip()
        assert len(marks) <= 2_000


@pytest.mark.parametrize("end", ["\n", ""])
def test_a_panel_ends_with_its_own_details(end: str) -> None:
    pin = "<details>\n<summary>\nPin {} (VIN)\n</summary>\n<p>5 V</p>\n</details>"
    body = pin.format(1) + "\n" + pin.format(2)
    source = (panel("Pins", body) + panel("After", "x")).rstrip("\n") + end
    text, marks = render(source + "Connect VBUS." * bool(end))
    assert [title for _, title, _ in panels(text, marks)] == ["Pins", "After"]
    assert answer_of(text, marks) == "Connect VBUS." * bool(end)
    # An opening tag in the text of a panel does not take the next one or the answer.
    text, marks = render(panel("Odd", "a <details> b") + panel("After", "x") + "Yes.")
    assert [title for _, title, _ in panels(text, marks)] == ["Odd", "After"]
    assert answer_of(text, marks) == "Yes."
    text, marks = render(panel("Odd", "a <details> b") + "Yes.")
    assert answer_of(text, marks) == "Yes."


def test_a_small_place_shows_the_answer_rather_than_the_panels() -> None:
    source = "".join(panel(f"T{n}", "x" * 3_000) for n in range(100)) + LINE + "Use <b>U1</b>."
    for copied in (False, True):
        place = GrowingText(64 * 1024, copied=copied)
        place.add("Before. ")
        shown = place.add(*render(source))
        assert "Before. " in shown and "Use **U1**." in shown
        assert len(shown) <= 66_000 and ("shortened" in shown) is not copied
        row = place.add(*render("\n\n|x|\n|-|\n| a<br>b |"))
        assert row.partition("[tool")[0].rstrip().endswith("| a<br>b |" if copied else "| a b |")
    assert GrowingText(10).add("x" * 30) == "x" * 11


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


def fed(pieces: list[str]) -> tuple[str, tuple[Mark, ...]]:
    """The same as ``render`` for a response in pieces."""
    parser, text, marks = HostedText(), "", ()
    for piece in [*pieces, None]:
        more, found = parser.feed(piece or "", final=piece is None)
        marks += shifted(found, len(text))
        text += more
    return text, marks


CODE = ("<b>x</b>", "&lt;i&gt;", "a<br>b", "<a href='https://x?a=1&amp;b=2'>", "**&amp;lt;**")


class Answers:
    """Puts an answer together from Markdown and HTML, and knows what is code in it."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)  # noqa: S311
        self.code: list[str] = []

    def _some_code(self) -> str:
        # The number says which one it is.
        self.code.append(f"{self.rng.choice(CODE)} c{len(self.code)}c")
        return self.code[-1]

    def inline(self, depth: int = 2) -> str:
        kinds = ["word", "net", "entity", "code", "ticks"]
        kind = self.rng.choice(kinds + ["b", "em", "a", "pair"] * bool(depth))
        if kind == "pair":
            return f"{self.inline(depth - 1)} {self.inline(depth - 1)}"
        if kind == "a":
            href = self.rng.choice(["https://x?a=1&amp;b=2", "https://x/a_b"])
            return f'<a href="{href}">{self.inline(0)}</a>'
        if kind in {"b", "em"}:
            return f"<{kind}>{self.inline(depth - 1)}</{kind}>"
        if kind in {"code", "ticks"}:
            ticks = "`" if kind == "code" else "``"
            return f"{ticks}{self._some_code()}{ticks}"
        return {"word": "U1", "net": "*_N", "entity": self.rng.choice(["&lt;", "&amp;lt;"])}[kind]

    def block(self, depth: int = 2) -> list[str]:
        kinds = ["text", "text", "fence", "table", "html"]
        kind = self.rng.choice(kinds + ["list", "list", "quote", "details"] * bool(depth))
        if kind == "text":
            return [self.inline() for _ in range(self.rng.randint(1, 2))]
        if kind == "fence":
            fence = self.rng.choice(["```", "~~~", "````"])
            return [fence + self.rng.choice(["", "html"]), self._some_code(), "", fence]
        if kind == "table":
            return ["| A | B |", "|---|---|", f"| {self.inline()} | 1<br>2 |"]
        if kind == "html":
            cells = f"<td>{self.inline()}</td><td>2</td>"
            return [f"<table><tr><th>A</th><th>B</th></tr><tr>{cells}</tr></table>"]
        inside = self.blocks(depth - 1)
        if kind == "details":
            return ["<details><summary>More</summary>", "", *inside, "", "</details>"]
        if kind == "quote":
            return [f"> {line}".rstrip() for line in inside]
        marker = self.rng.choice(["- ", "* ", "+ ", "1. ", "1) "])
        return [marker + inside[0], *(" " * len(marker) + line for line in inside[1:])]

    def blocks(self, depth: int) -> list[str]:
        first, *rest = [self.block(depth) for _ in range(self.rng.randint(1, 2))]
        return [*first, *(line for block in rest for line in ("", *block))]


@pytest.mark.parametrize("seed", range(60))
def test_any_answer_is_read_the_same_in_pieces_and_its_code_never_changes(seed: int) -> None:
    answers = Answers(seed)
    source = "\n".join([*answers.blocks(2), "", *answers.blocks(1), "", "End"])
    whole = render(source)
    for at in range(1, len(source)):
        assert fed([source[:at], source[at:]]) == whole, at
    assert fed([*source]) == whole
    for plain in (True, False):
        shown = as_shown(*whole, plain=plain)
        for code in answers.code:
            assert shown.count(code) == 1, code
            shown = shown.replace(code, "")
        # And what is not code did change.
        assert not any(tag in shown for tag in ("<b>", "<em>", "<a ", "<table", "<br>")), shown


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
@pytest.mark.parametrize(
    "first", ["- ", "* ", "+ ", "1. ", "1) ", "> ", "- - ", "- 1. ", "> - ", "- > ", "- a\n  - "]
)
def test_code_in_a_list_or_a_quote(first: str, fence: str) -> None:
    line = first.rpartition("\n")[2]
    following = "".join(character if character in "> " else " " for character in line)
    code = f"{first}{fence}html\n{following}<b>x</b> &amp;<br>\n{following}{fence}\n"
    text, marks = render(f"{code}\n<b>after</b> it")
    assert as_shown(text, marks, plain=True) == f"{code}\n**after** it"


OPEN_LINE = LINE.replace("</p>", "")
OPEN_PANEL = panel("Nets &amp; pins", "47 nets").replace("</details>", "")
# What is not as the service writes it today: the source, its panels and the answer.
IN_DOUBT = [
    (panel("T", "x")[:-1] + "  \nUse **U1**.", ["T"], "Use **U1**."),
    (panel("T", "x")[:-1] + " \t \n" + panel("B", "y") + "Yes.", ["T", "B"], "Yes."),
    (panel("T", "x")[:-1] + " ", ["T"], ""),
    (panel("T", "x")[:-1] + "Use U1.\nYes.", ["T"], "Use U1.\nYes."),
    (LINE[:-1] + "  \nUse U1.", [], "Use U1."),
    (OPEN_LINE + "Use <b>U1</b>.\n", [], "Checking *_N & /A\nUse **U1**."),
    (OPEN_LINE + "<p>Use U1.</p>\nYes.", [], "Checking *_N & /A\n<p>Use U1.</p>\nYes."),
    ("So:" + OPEN_LINE + LINE + "Yes.", [], "So:\nChecking *_N & /A\n\nYes."),
    (OPEN_LINE + panel("T", "<p>x</p>") + "Yes.", ["T"], "Checking *_N & /A\n\nYes."),
    (OPEN_PANEL + "Yes.", [], "Nets & pins\n\n47 nets\nYes."),
    (OPEN_PANEL + "No.\n" + panel("T", "x") + "Yes.", ["T"], "Nets & pins\n\n47 nets\nNo.\n\nYes."),
    (OPEN_PANEL + LINE + "Yes.", [], "Nets & pins\n\n47 nets\n\nYes."),
    (panel("T", "x") + OPEN_PANEL.partition("</summary>")[0], ["T"], "Nets & pins"),
    (panel("T", "a <details>x</details> b").replace("b</details>", "b\nYes."), [], None),
]


@pytest.mark.parametrize(("source", "titles", "answer"), IN_DOUBT)
def test_in_doubt_it_is_the_answer(source: str, titles: list[str], answer: str | None) -> None:
    whole = text, marks = render(source)
    assert [title for _, title, _ in panels(text, marks)] == titles
    shown = as_shown(text, marks, plain=True, answer_only=True)
    assert shown.endswith("Yes.") if answer is None else shown.strip("\n") == answer
    assert "tool-call" not in shown
    for at in range(1, len(source)):
        assert fed([source[:at], source[at:]]) == whole, at
    assert fed([*source]) == whole


@pytest.mark.parametrize("block", [panel("T", "<details>x</details>\ny"), LINE])
def test_a_block_that_was_cut_off_is_left_out(block: str) -> None:
    source = "Before." + block
    begins = source.index("color: grey;") + len("color: grey;") + 2
    for at in range(begins, source.rindex("</") + 1):
        for pieces in ([source[:at]], [*source[:at]]):
            parser = HostedText()
            text = "".join(parser.feed(piece)[0] for piece in pieces)
            text += parser.feed("", final=True, cut_off=True)[0]
            assert text == "Before." and parser.feed("", final=True) == ("", ()), at
    # Another panel says that the one before it was never closed, whatever is still to come.
    source = OPEN_PANEL + panel("T", "x") + "No."
    assert HostedText().feed(source, final=True, cut_off=True) == render(source)


@pytest.mark.parametrize("seed", range(40))
def test_any_pieces_give_the_same_text(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311
    blocks = [LINE, panel("A", "<p>1</p>"), panel("A", "<p>1</p>"), panel("B & C", "```\n*")]
    parts = [
        rng.choice([*MARKDOWN, *blocks, "<b>", "a <br>", "`", "<table>", "- "])
        + rng.choice(["", "\n", "\n\n"])
        for _ in range(6)
    ]
    source = "".join(parts)
    whole = render(source)
    for _ in range(10):
        cuts = [0, *sorted(rng.choices(range(len(source) + 1), k=rng.randint(0, 25))), None]
        assert fed([source[a:b] for a, b in zip(cuts, cuts[1:], strict=False)]) == whole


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
    html = {"type": "copper.text", "data": "<b>x</b>", "marks": [[0, 8, None, "", "**x**"]]}
    assert json_event(html)["data"] == "**x**"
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
    more = rng.choice(MARKDOWN)
    answer = ANSWER + "\n\n" + SHOWN.get(more, more).rstrip()
    source = RESPONSE + "\n\n" + more.rstrip()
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
        # So is what only the rest decides on: line breaks, or code that is not closed.
        begins = source.index("This is a")
        cuts = [
            n
            for n in rng.sample(range(1, len(ANSWER)), 100)
            if HostedText().feed(ANSWER[:n])[0] == ANSWER[:n] and ANSWER[n] != "\n"
        ]
        at = begins + cuts[0]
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
    assert "".join(text for text, _ in stored).endswith(more.rstrip())
    assert live.panels == replayed.panels
    assert [title for title, _content in live.panels.values()] == names
    assert [title for message in stored for _, title, _ in panels(*message)] == names
    for raw in RAW:
        assert raw in answer or raw not in live.answer + live.thoughts, raw


@pytest.mark.parametrize(
    "source", [IN_DOUBT[0][0], IN_DOUBT[5][0], IN_DOUBT[10][0]], ids=["blanks", "line", "panel"]
)
async def test_an_acp_client_gets_what_was_never_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hosted: Any,  # noqa: F811
    source: str,
) -> None:
    del hosted
    frames: list[dict[str, Any]] = []

    class Script(Socket):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            self.frames = iter(frames)

    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", Script)
    text, marks = render(source)
    answer = answer_of(text, marks)
    expected = [(title, output) for _, title, output in panels(text, marks)]
    # Every position. Those where the parser gives out the same are one case for the agent.
    cases = {}
    for at in range(1, len(source)):
        pieces = (source[:at], source[at:])
        answers, preview = HostedText(), HostedText()
        given = [answers.feed(pieces[0]), answers.feed(pieces[1], final=True)]
        cases[repr([*given, *map(preview.feed, pieces)])] = pieces
    agent = await connect(opt_in=False)
    conn: Any = agent.conn
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    live: dict[str, tuple[Any, Any]] = {}
    for pieces in cases.values():
        frames[:] = [*map(status, pieces), response(pieces[0]), response(pieces[1], final=True)]
        conn.updates.clear()
        await agent.prompt(session, [text_block("Which pin?")])
        turn = View().add(conn.updates)
        assert turn.answer == answer and [*turn.panels.values()] == expected, pieces
        live |= turn.panels
    conn.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    replayed = View().add(conn.updates)
    assert texts(conn.updates, "agent_message_chunk") == [answer] * len(cases)
    assert replayed.panels == live and len(live) == len(expected) * len(cases)


ENDINGS: dict[str, Any] = {
    "cancelled": None,
    "dropped": ConnectionClosedError(None, None),
    "ended by the service": {
        "type": "final",
        "chat_response": {"success": False, "error": "Restarting.", "resumable": True},
    },
    "failed": {"type": "final", "chat_response": {"success": False, "error": "It failed."}},
    "refused": {"type": "error", "code": "chat_request_invalid", "status": 400, "message": "No."},
}


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("block", [panel("DRC", "Result"), LINE], ids=["panel", "line"])
async def test_a_block_that_was_cut_off_does_not_come_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hosted: Any,  # noqa: F811
    block: str,
    ending: str,
) -> None:
    del hosted
    whole = "Before." + block + "Done."
    attempts = [
        [response(whole.partition("</details>" if "details" in block else "</p>")[0])],
        [response(whole, final=True)],
    ]
    if ENDINGS[ending] is not None:
        attempts[0].append(ENDINGS[ending])
    waiting = asyncio.Event()

    class Script(Socket):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            super().__init__()
            self.frames = iter(attempts.pop(0))

        async def recv(self) -> str:
            frame = next(self.frames, None)
            if frame is None:
                waiting.set()
                await asyncio.Event().wait()
            if isinstance(frame, BaseException):
                raise frame
            return json.dumps(frame)

    monkeypatch.setattr("copper_pilot_cli.copper_graph._jitter", lambda _delay: 0.05)
    monkeypatch.setattr(
        "copper_pilot_cli.copper_graph._TurnRun._wait_until_reachable", AsyncMock(return_value=True)
    )
    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", HostedChatClient)
    monkeypatch.setattr("copper_pilot_cli.copper_protocol.connect", Script)
    agent = await connect(opt_in=False)
    conn: Any = agent.conn
    session = (await agent.new_session(cwd=str(tmp_path))).session_id

    async def reloaded() -> View:
        shown = len(conn.updates)
        await agent.load_session(cwd=str(tmp_path), session_id=session)
        return View().add(conn.updates[shown:])

    turn = asyncio.create_task(agent.prompt(session, [text_block("Check it")]))
    if ending == "cancelled":
        await asyncio.wait_for(waiting.wait(), 10)
        await agent.cancel(session)
        await turn
        assert View().add(conn.updates).answer == "Before."
        await agent.prompt(session, [text_block("/resume")])
    elif ending == "refused":  # not run again
        with contextlib.suppress(RequestError):
            await turn
    else:
        await asyncio.wait_for(turn, 15)
    live = View().add(conn.updates)
    replayed = await reloaded()
    assert len(attempts) == (ending == "refused")
    text, marks = render("Before." if ending == "refused" else whole)
    assert live.answer == replayed.answer == answer_of(text, marks)
    assert live.panels == replayed.panels
    expected = [(title, output) for _, title, output in panels(text, marks)]
    assert [*live.panels.values()] == expected
