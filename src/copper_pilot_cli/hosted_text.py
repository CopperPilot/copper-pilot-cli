"""Takes a hosted response apart: the answer, and what the service put between it.

The service writes its own HTML into the same string as the answer: status lines, the
output of its tools in panels, and pictures. Each has one exact form (``_BLOCKS``). Only
these, outside code, are taken out and converted. All the rest is the answer and stays as
the agent wrote it: net names, tables, code and the HTML it may contain.

``HostedText`` does this for a response in any number of pieces, with the same result.
The live turn, the saved chat and its replay all use what it says about the response. The
saved text keeps the panels, as the model reads them in the history; ``Mark`` says where
they are, for clients that show them apart from the answer.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

from markdownify import markdownify

# ``AIMessage.additional_kwargs``: the marks of the message's content.
MARKS_KEY = "copper_marks"
# The answer and everything else have a budget of their own, in bytes.
MAX_TEXT_BYTES = 1024 * 1024
# The service reports its own failures in a panel of this title. That is for the user to
# read, not the output of a tool.
_ERROR_TITLE = "Error"
# More than any client is shown of one.
_SHORT_PANEL_CHARS = 8_000

_TERMINAL_ESCAPE = re.compile(r"\x1b(?:\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_FENCE = re.compile(r"[ \t]*(`{3,}(?=[^`]*$)|~{3,})")
# The beginning of a line that may still become one.
_MAYBE_FENCE = re.compile(r"[ \t]*(`{1,2}|`{3,}[^`]*|~{1,2}|~{3,}.*)?")


class _Block(NamedTuple):
    opening: str
    closing: str
    title: bool = False
    # Status lines and panels always begin a line; a picture may follow any text.
    begins_line: bool = True


_PANEL = (
    "<details class='tool-call'><summary class='tool-call' style='font-size: 0.8em; color: grey;'>"
)
_BLOCKS = (
    _Block('<p class="tool-call" style="font-size: 0.8em; color: grey;">', "</p>"),
    _Block(_PANEL, "</details>", title=True),
    _Block(
        '<div style="text-align: center; padding: 10px;">\n  <img src="data:',
        "</div>",
        begins_line=False,
    ),
    _Block(
        '<div style="overflow-x: auto; white-space: nowrap; padding: 10px; '
        'border-radius: 5px; margin: 10px 0;">\n  <a href="',
        "</div>",
        begins_line=False,
    ),
)


@dataclass(frozen=True, slots=True)
class Mark:
    """``text[start:end]`` is not the answer; with a title it is the output of a tool."""

    start: int
    end: int
    title: str | None = None
    # Panels: the same for the same output, in a preview and in the final response.
    key: str = ""


def clean(text: str) -> str:
    """Without terminal escape sequences and control characters."""
    text = _TERMINAL_ESCAPE.sub("", text)
    return "".join(character for character in text if character in "\n\t" or ord(character) >= 32)


def to_markdown(source: str) -> str:
    """HTML as Markdown that is safe to print."""
    converted = markdownify(
        _SCRIPT.sub("", source), escape_asterisks=False, escape_underscores=False
    )
    return clean(converted).strip()


def clip(text: str, limit: int) -> str:
    """At most ``limit`` bytes of UTF-8, and a note when that is not all."""
    if len(text) * 4 <= limit or len(data := text.encode()) <= limit:
        return text
    cut = data[: max(0, limit)].decode(errors="ignore")
    return f"{cut}\n[truncated]" if cut else ""


class HostedText:
    """One response, fed in pieces; what comes back only ever grows."""

    def __init__(self, *, block_bytes: int = MAX_TEXT_BYTES) -> None:
        self._block_bytes = block_bytes
        self._left = {"answer": MAX_TEXT_BYTES, "blocks": MAX_TEXT_BYTES}
        self._held = ""  # cannot be decided on yet
        self._fence = ""  # of the code block that is open
        self._line_begins = True
        self._blank = ""  # from the last line break: only written when something follows
        self._started = self._answered = self._after_block = False
        self._text = ""
        self._marks: list[Mark] = []

    def feed(self, value: str, *, final: bool = False) -> tuple[str, tuple[Mark, ...]]:
        """What can be written now. With ``final``, that is all the rest."""
        text = self._held + clean(value)
        self._held = text[self._take(text, final) :]
        written, marks = self._text, tuple(self._marks)
        self._text, self._marks = "", []
        return written, marks

    # --------------------------------------------------------------- reading

    def _take(self, text: str, final: bool) -> int:  # noqa: FBT001
        at = 0
        while at < len(text):
            begins = self._line_begins
            newline = text.find("\n", at)
            whole = newline >= 0 or final
            end = newline + 1 if newline >= 0 else len(text)
            line = text[at:end].rstrip("\n")
            if self._fence:
                if begins and self._opens(text, at, final) is not None:
                    # An example in the code, or the code was never finished: that is only
                    # known once the code block ends.
                    after = self._fence_end(text, at, final)
                    if after is None and not final:
                        return at
                    if after is None:
                        self._fence = ""
                        continue
                    self._answer(text[at:after])
                    self._fence = ""
                    at = after
                    continue
                if begins and not whole and not line.strip(" \t" + self._fence[0]):
                    return at
                if begins and self._closes(line):
                    self._fence = ""
            else:
                found = self._block(text, at, end, final, begins=begins)
                if found is not None:
                    start, block = found
                    if start > at:
                        self._answer(text[at:start])
                        self._line_begins = False
                    if block is None:
                        return start
                    close = self._block_end(text, start, block, final)
                    if close is None:
                        return start
                    self._write_block(text[start:close], block)
                    at = close
                    # The line break after a block belongs to it.
                    self._line_begins = True
                    continue
                if begins and not whole and _MAYBE_FENCE.fullmatch(line):
                    return at
                fence = _FENCE.match(line) if begins else None
                if fence is not None:
                    self._fence = fence[1]
            self._answer(text[at:end])
            self._line_begins = newline >= 0
            at = end
        return at

    def _opens(self, text: str, at: int, final: bool) -> _Block | None:  # noqa: FBT001
        """The block that begins here, or may when more arrives."""
        for block in _BLOCKS:
            if text.startswith(block.opening, at) or (
                not final
                and len(text) - at < len(block.opening)
                and block.opening.startswith(text[at:])
            ):
                return block
        return None

    def _block(
        self, text: str, at: int, end: int, final: bool, *, begins: bool
    ) -> tuple[int, _Block | None] | None:
        """Where a block begins in this line, and which; None for it may be one."""
        start = text.find("<", at, end)
        while start >= 0:
            block = self._opens(text, start, final)
            if block is not None and (not block.begins_line or (begins and start == at)):
                return start, block if text.startswith(block.opening, start) else None
            start = text.find("<", start + 1, end)
        return None

    def _block_end(self, text: str, start: int, block: _Block, final: bool) -> int | None:  # noqa: FBT001
        at = start + len(block.opening)
        while (close := text.find(block.closing, at)) >= 0:
            at = close + len(block.closing)
            # A panel is closed at the end of a line: its content may have such a tag too.
            if not block.title or text.startswith("\n", at) or (final and at == len(text)):
                return at
        return len(text) if final else None

    def _closes(self, line: str) -> bool:
        line = line.strip(" \t")
        return len(line) >= len(self._fence) and not line.strip(self._fence[0])

    def _fence_end(self, text: str, at: int, final: bool) -> int | None:  # noqa: FBT001
        while at < len(text):
            newline = text.find("\n", at)
            if newline < 0 and not final:
                return None
            end = newline + 1 if newline >= 0 else len(text)
            if self._closes(text[at:end].rstrip("\n")):
                return end
            at = end
        return None

    # --------------------------------------------------------------- writing

    def _mark(self, text: str, title: str | None = None, key: str = "") -> None:
        self._marks.append(Mark(len(self._text), len(self._text) + len(text), title, key))
        self._text += text

    def _answer(self, text: str) -> None:
        text = self._blank + text
        end = len(text.rstrip())
        fresh = not self._started or self._after_block
        newline = end if fresh and not end else text.find("\n", end)
        body, self._blank = (text, "") if newline < 0 else (text[:newline], text[newline:])
        if not body:
            return
        if fresh:
            # Blank lines go, or one takes their place; the first line stays as it is.
            lead = body[: len(body) - len(body.lstrip())]
            body = body[lead.rfind("\n") + 1 :]
        body = clip(body, self._left["answer"])
        if not body:
            return
        if self._after_block and self._answered:
            self._text += "\n\n"
        elif self._after_block:
            self._mark("\n\n")
        self._left["answer"] -= len(body.encode())
        self._text += body
        self._started = self._answered = True
        self._after_block = False

    def _write_block(self, source: str, block: _Block) -> None:
        self._blank = ""
        title = None
        body = source
        if block.title:
            name, _, body = source.removeprefix(block.opening).partition("</summary>")
            title = " ".join(html.unescape(name).split())
            body = body.removesuffix(block.closing)
        body = to_markdown(body)
        # A picture is part of the answer, and worth nothing in part.
        limit = min(self._block_bytes, self._left["blocks"])
        if not block.begins_line and len(body.encode()) > limit:
            return
        body = clip(body, limit)
        self._left["blocks"] -= len(body.encode())
        text = "\n\n".join(part for part in (title, body) if part)
        if not text and title is None:
            return
        gap = "\n\n" if self._started else ""
        if block.begins_line and title != _ERROR_TITLE:
            key = hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()[:12]
            self._mark(gap + text, title, key if title is not None else "")
        else:
            if self._answered:
                self._text += gap
            elif gap:
                self._mark(gap)
            self._text += text
            self._answered = True
        self._started = self._after_block = True


def render(value: str) -> tuple[str, tuple[Mark, ...]]:
    """A complete response."""
    return HostedText().feed(value, final=True)


# ------------------------------------------------------------------ for clients


def plain_marks(marks: Sequence[Mark]) -> list[list[Any]]:
    """For JSON; ``as_marks`` reads them back."""
    return [[mark.start, mark.end, mark.title, mark.key] for mark in marks]


def shifted(marks: Sequence[Mark], by: int) -> tuple[Mark, ...]:
    """The marks after the text got longer, or lost its beginning."""
    return tuple(
        replace(mark, start=max(0, mark.start + by), end=mark.end + by)
        for mark in marks
        if mark.end + by > 0
    )


def shorten_panels(text: str, marks: Sequence[Mark], limit: int) -> tuple[str, tuple[Mark, ...]]:
    """Keep only the beginning of panels, oldest first, until ``text`` fits if it can."""
    marks = tuple(marks)
    for index, mark in enumerate(marks):
        if len(text.encode()) <= limit:
            break
        mark = marks[index]  # may have moved
        cut = mark.end - mark.start - _SHORT_PANEL_CHARS
        if mark.title is not None and cut > 0:
            text = text[: mark.end - cut] + text[mark.end :]
            moved = shifted(marks[index + 1 :], -cut)
            marks = (*marks[:index], replace(mark, end=mark.end - cut), *moved)
    return text, marks


def as_marks(value: Any, length: int) -> tuple[Mark, ...]:
    """Marks read back from a saved chat or an event; anything odd is left out."""
    found: list[Mark] = []
    for item in value if isinstance(value, (list, tuple)) else ():
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            continue
        start, end, title, key = item
        last = found[-1].end if found else 0
        if (
            isinstance(start, int)
            and isinstance(end, int)
            and last <= start < end <= length
            and (title is None or isinstance(title, str))
            and isinstance(key, str)
        ):
            found.append(Mark(start, end, title, key))
    return tuple(found)


def answer_of(text: str, marks: Sequence[Mark]) -> str:
    """``text`` without status lines and panels."""
    parts, at = [], 0
    for mark in marks:
        parts.append(text[at : mark.start])
        at = mark.end
    return "".join([*parts, text[at:]])


def status_lines(text: str, marks: Sequence[Mark]) -> Iterator[str]:
    for mark in marks:
        if mark.title is None and (line := text[mark.start : mark.end].strip()):
            yield line


def panels(text: str, marks: Sequence[Mark]) -> Iterator[tuple[str, str, str]]:
    """Key, title and output of every panel."""
    for mark in marks:
        if mark.title is not None:
            output = text[mark.start : mark.end].strip("\n").removeprefix(mark.title)
            yield mark.key, mark.title or "Tool output", output.strip("\n")


def message_marks(message: Any) -> tuple[Mark, ...]:
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return ()
    return as_marks(
        (getattr(message, "additional_kwargs", None) or {}).get(MARKS_KEY), len(content)
    )


__all__ = [
    "MARKS_KEY",
    "HostedText",
    "Mark",
    "answer_of",
    "as_marks",
    "clean",
    "message_marks",
    "panels",
    "plain_marks",
    "render",
    "shifted",
    "shorten_panels",
    "status_lines",
    "to_markdown",
]
