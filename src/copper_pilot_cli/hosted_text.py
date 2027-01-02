"""Takes a hosted response apart: the answer, and what the service put between it.

The service writes its own HTML into the same string as the answer: status lines, the
output of its tools in panels, and pictures. Each has one exact form (``_BLOCKS``). Only
these, outside code, are taken out and converted. All the rest is the answer and is kept as
the agent wrote it: net names, tables, code and the HTML it may contain.

Where the answer is shown, its simple HTML (bold, italics, line breaks, links, tables) reads
as Markdown: a ``Mark`` says which Markdown takes the place of which HTML, so that the live
turn and its replay show the same. What prints the Markdown itself also wants the character
references (``&lt;``) as characters (``plain``); what renders it does that on its own.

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
from html.entities import html5
from typing import Any, NamedTuple

from markdownify import MarkdownConverter

# ``AIMessage.additional_kwargs``: the marks of the message's content.
MARKS_KEY = "copper_marks"
# The answer and everything else have a budget of their own, in bytes.
MAX_TEXT_BYTES = 1024 * 1024
# The service reports its own failures in a panel of this title. That is for the user to
# read, not the output of a tool.
_ERROR_TITLE = "Error"
_SHORTENED = "[tool output shortened]"
# More than any client is shown of one.
_SHORT_PANEL_CHARS = 8_000

_TERMINAL_ESCAPE = re.compile(r"\x1b(?:\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_FENCE = re.compile(r"[ \t]*(`{3,}(?=[^`]*$)|~{3,})")
_LIST_ITEM = re.compile(r"[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]")
# What may be shown as something else, and the code that stays as it is.
_SPECIAL = re.compile(
    r"(?P<ticks>`+)"
    r"|(?P<reference>&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});)"
    r"|<(?:(?P<br>br)\s*/?|(?P<tag>strong|table|code|pre|em|b|i|a)(?P<attributes>\s[^<>]*)?)>",
    re.IGNORECASE,
)
# The end of a piece that may still become one.
_MAYBE_SPECIAL = re.compile(
    r"<(?:[A-Za-z]{0,6}|[A-Za-z]{1,6}\s[^<>]{0,2000})/?|&#?[A-Za-z0-9]{0,31}"
)
# Where a paragraph ends: nothing but a table and ``pre`` reaches further.
_PARAGRAPH_END = re.compile(
    r"\n(?=[ \t]*(?:\n|`{3}|~{3})|<details class='tool-call'|<p class=\"tool-call\")"
)
_TICKS = re.compile("`+")
# Takes the place of code while the HTML around it is converted.
_HELD = "\ue000"
_TABLE_TAG = re.compile(r"<(/?)table\b[^<>]*>", re.IGNORECASE)
_TABLE_CELL = re.compile(r"<t[dh]\b", re.IGNORECASE)
_NOT_IN_A_TABLE = re.compile(r"^[ \t]*(?:`{3}|~{3}|<details class='tool-call')", re.MULTILINE)
_DETAILS_TAG = re.compile(r"<(/?)details\b[^<>]*>", re.IGNORECASE)
# How many pieces of HTML one answer may have converted; any more stay as they are.
_MAX_CONVERTED = 2_000
# ``Mark.key`` of a character reference.
_REFERENCE = "reference"
# And of a line break in a row of a Markdown table. Markdown has no other way to write it, so
# the tag stays where the Markdown goes on to another program; the terminal shows a space.
_ROW_BREAK = "row"
# The beginning of a line that may still become one.
_MAYBE_FENCE = re.compile(r"[ \t]*(`{1,2}|`{3,}[^`]*|~{1,2}|~{3,}.*)?")
# The same for a list item, and for the line below the head of a Markdown table.
_MAYBE_ITEM = re.compile(r"[ \t]*([*+]|\d{1,9}[.)]?|[-:|][-:| \t]*)")
_TABLE_LINE = re.compile(r"[ \t]*(?=[^|]*\|)[-:|][-:| \t]*")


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
_MAYBE_BLOCK = re.compile(r"<(?=[dp]|\Z)")


@dataclass(frozen=True, slots=True)
class Mark:
    """``text[start:end]`` is not the answer; with a title it is the output of a tool.

    With ``shown`` it is a piece of HTML in the answer, and that is its Markdown.
    """

    start: int
    end: int
    title: str | None = None
    # Panels: the same for the same output, in a preview and in the final response.
    key: str = ""
    shown: str | None = None


class _Piece(NamedTuple):
    """A part of a line that is code, or is shown as something else."""

    start: int
    # None: more has to arrive.
    end: int | None
    shown: str | None = None
    key: str = ""


def clean(text: str) -> str:
    """Without terminal escape sequences and control characters."""
    text = _TERMINAL_ESCAPE.sub("", text)
    return "".join(character for character in text if character in "\n\t" or ord(character) >= 32)


def to_markdown(source: str) -> str:
    """HTML as Markdown that is safe to print."""
    converter = MarkdownConverter(escape_asterisks=False, escape_underscores=False)
    return clean(converter.convert(_SCRIPT.sub("", source))).strip()


class _AnswerConverter(MarkdownConverter):
    """For HTML in an answer: text that looks like a tag must not become one."""

    def escape(self, text: str, parent_tags: Any) -> str:
        text = super().escape(text, parent_tags)  # ty: ignore[missing-attribute]
        return re.sub(r"<(?=[A-Za-z/!?])", "&lt;", text)


def _code_spans(text: str) -> Iterator[tuple[int, int]]:
    runs = [found.span() for found in _TICKS.finditer(text)]
    closing: list[int | None] = []
    later: dict[int, int] = {}
    for index in reversed(range(len(runs))):
        length = runs[index][1] - runs[index][0]
        closing.append(later.get(length))
        later[length] = index
    closing.reverse()
    index = 0
    while index < len(runs):
        end = closing[index]
        if end is not None:
            yield runs[index][0], runs[end][1]
            index = end
        index += 1


def _without_references(text: str) -> str:
    """With characters in place of the references to them, outside code."""
    parts, at = [], 0
    for start, end in _code_spans(text):
        parts += [html.unescape(text[at:start]), text[start:end]]
        at = end
    return "".join([*parts, html.unescape(text[at:])])


def _converted(source: str) -> str | None:
    """A piece of an answer as Markdown; None if it has to stay HTML."""
    # Markdown code in it is not HTML.
    code, parts, at = [], [], 0
    for start, end in _code_spans(source):
        parts += [source[at:start], _HELD]
        code.append(source[start:end])
        at = end
    if _HELD in source:
        return None
    source = "".join([*parts, source[at:]])
    try:
        converter = _AnswerConverter(escape_asterisks=False, escape_underscores=False)
        first, *rest = clean(converter.convert(_SCRIPT.sub("", source))).split(_HELD)
    except RecursionError:
        return None
    if len(rest) != len(code):
        return None
    return first + "".join(span + text for span, text in zip(code, rest, strict=True))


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
        self._in_code = False  # an indented code block
        self._in_table = self._in_row = False  # of a Markdown table
        self._gap = True  # a line that is indented far is code if it comes after a blank one,
        self._in_list = False  # unless it belongs to a list
        self._converted = 0
        self._last = ""  # character that was read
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

    def _take(self, text: str, final: bool) -> int:  # noqa: FBT001, PLR0915
        at = 0
        end = 0
        scan = _Scan(text, final)
        found: tuple[int, _Block | None] | None = None
        while at < len(text):
            begins = self._line_begins
            if at >= end:
                newline = text.find("\n", at)
                whole = newline >= 0 or final
                end = newline + 1 if newline >= 0 else len(text)
                line = text[at:end].rstrip("\n")
                found = None if self._fence else self._block(text, at, end, final, begins=begins)
            if self._fence:
                if begins and self._opens(text, at, final) is not None:
                    # An example in the code, or the code was never finished: that is only
                    # known once the code block ends.
                    after = self._fence_end(text, at, final)
                    if after is None and not final:
                        return at
                    if after is None:
                        self._fence = ""
                        end = at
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
                if begins and (found is None or found[0] > at):
                    if not whole and (_MAYBE_FENCE.fullmatch(line) or _MAYBE_ITEM.fullmatch(line)):
                        return at
                    fence = _FENCE.match(line)
                    if fence is not None:
                        self._fence = fence[1]
                        self._gap = True
                        self._answer(text[at:end])
                        self._line_begins = newline >= 0
                        at = end
                        continue
                    self._in_code = self._begin_line(line)
                if not self._in_code and self._converted < _MAX_CONVERTED:
                    piece = scan.piece(
                        at, end if found is None else found[0], self._last, in_row=self._in_row
                    )
                    if piece is not None:
                        if piece.start > at:
                            self._answer(text[at : piece.start])
                            self._line_begins = False
                        if piece.end is None:
                            return piece.start
                        self._write_piece(text, piece, scan)
                        self._line_begins = False
                        at = piece.end
                        continue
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
                    self._line_begins = self._gap = True
                    self._in_list = self._in_code = False
                    end = at
                    continue
                if not whole and not self._in_code and (start := scan.maybe(at)) is not None:
                    if start > at:
                        self._answer(text[at:start])
                        self._line_begins = False
                    return start
            self._answer(text[at:end])
            self._line_begins = newline >= 0
            at = end
        return at

    def _begin_line(self, line: str) -> bool:
        """Whether this line is an indented code block."""
        content = line.lstrip()
        if not content:
            self._gap = True
            self._in_table = False
            return False
        self._in_table = self._in_table or _TABLE_LINE.fullmatch(line) is not None
        self._in_row = self._in_table or content.startswith("|")
        indent = line[: len(line) - len(content)].expandtabs(4)
        if len(indent) >= 4 and self._gap and not self._in_list:
            return True
        self._gap = False
        if _LIST_ITEM.match(line):
            self._in_list = True
        elif not indent:
            self._in_list = False
        return False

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
        for found in _MAYBE_BLOCK.finditer(text, at, end):
            start = found.start()
            block = self._opens(text, start, final)
            if block is not None and (not block.begins_line or (begins and start == at)):
                return start, block if text.startswith(block.opening, start) else None
        return None

    def _block_end(self, text: str, start: int, block: _Block, final: bool) -> int | None:  # noqa: FBT001
        begin = start + len(block.opening)
        if not block.title:
            close = text.find(block.closing, begin)
            return close + len(block.closing) if close >= 0 else len(text) if final else None
        # Panels never hold another one, but may hold details of their own.
        following = text.find("\n" + block.opening, begin)
        limit = following + 1 if following >= 0 else len(text)
        depth, first = 1, None
        for tag in _DETAILS_TAG.finditer(text, begin, limit):
            at = tag.end()
            if not tag[1]:
                depth += 1
                continue
            # A panel is closed at the end of a line: its text may have such a tag too.
            ends_line = text.startswith("\n", at) or (final and at == len(text))
            if ends_line and first is None:
                first = at
            if depth > 1:
                depth -= 1
            elif ends_line:
                return at
        if following < 0 and not final:
            return None
        return first or limit  # the text has an opening tag too many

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
        self._last = text[-1:] or self._last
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

    def _write_piece(self, text: str, piece: _Piece, scan: _Scan) -> None:
        """Code as it is, or HTML and its Markdown."""
        source = text[piece.start : piece.end]
        shown = piece.shown
        if shown is not None and piece.key == "table" and piece.end is not None:
            # A table is a paragraph of its own, and indented like its first line.
            fresh = not self._started or self._after_block
            before = 0 if fresh else 2 - min(2, self._blank.count("\n"))
            indent = self._blank.rpartition("\n")[2]
            shown = shown.strip("\n").replace("\n", "\n" + indent)
            if before:
                shown = "\n" * before + indent + shown
            shown += "\n" * scan.breaks_after(piece.end)
        self._answer(source)
        if shown is None or not self._text.endswith(source):
            return  # code, or there was no room for it
        key = piece.key if piece.key in {_REFERENCE, _ROW_BREAK} else ""
        end = len(self._text)
        self._marks.append(Mark(end - len(source), end, None, key, shown))
        self._converted += 1

    def _write_block(self, source: str, block: _Block) -> None:
        self._blank = self._last = ""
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


class _Scan:
    """Finds the code and the simple HTML in the lines of a text."""

    def __init__(self, text: str, final: bool) -> None:  # noqa: FBT001
        self._text = text
        self._final = final
        self._paragraph = (0, -1)  # where the last one that was looked at begins and ends
        # Something that is not closed is looked for once, not for every opening.
        self._open_until: dict[str, int] = {}

    def maybe(self, at: int) -> int | None:
        """Where the last line has the beginning of something, if it does."""
        for character in "<&":  # a link may have the other one in its address
            start = self._text.rfind(character, at)
            if start >= 0 and _MAYBE_SPECIAL.fullmatch(self._text, start):
                return start
        return None

    def piece(self, at: int, end: int, last: str, *, in_row: bool) -> _Piece | None:
        text = self._text
        while (found := _SPECIAL.search(text, at, end)) is not None:
            start = found.start()
            at = found.end()
            if (text[start - 1] if start else last) == "\\":
                at = start + 1
                continue
            piece = self._one(found, in_row=in_row)
            if piece is None:
                continue
            if piece.end is not None and piece.shown is None and piece.end <= end:
                at = piece.end  # code within the line
                continue
            return piece
        return None

    def breaks_after(self, at: int) -> int:
        """How many line breaks are missing to a blank line, if anything follows."""
        rest = self._after_spaces(at)
        return 0 if rest == len(self._text) else 2 - min(2, self._text.count("\n", at, rest))

    def _after_spaces(self, at: int) -> int:
        while at < len(self._text) and self._text[at].isspace():
            at += 1
        return at

    def _one(self, found: re.Match[str], *, in_row: bool) -> _Piece | None:
        start, end = found.span()
        if reference := found["reference"]:
            shown = clean(html.unescape(reference)).replace("\xa0", " ")
            known = reference[1] == "#" or reference[1:] in html5
            return _Piece(start, end, shown, _REFERENCE) if known else None
        if found["br"]:
            return self._line_break(start, end, in_row=in_row)
        name = (found["ticks"] or found["tag"]).lower()
        if name == "a" and "href" not in (found["attributes"] or "").lower():
            return None
        close = self._close(name, start, end)
        if close is None or close < 0:
            return _Piece(start, None) if close is None else None
        source = self._text[start:close]
        if name.startswith("`") or name in {"code", "pre"}:
            return _Piece(start, close)
        if name == "table":
            if not _TABLE_CELL.search(source) or _NOT_IN_A_TABLE.search(source):
                return None
            if not self._final and self._after_spaces(close) == len(self._text):
                return _Piece(start, None)  # whether a blank line follows
        elif source.count("`") % 2:
            return None
        shown = _converted(source)
        # Nested too deep, or with many empty columns.
        if shown is None or len(shown) > 2 * len(source) + 1_000:
            return _Piece(start, close)
        if name == "table" and "|" not in shown:
            return None
        if in_row:
            shown = re.sub(r"\s*\n\s*", " ", shown)
        return _Piece(start, close, shown, name)

    def _line_break(self, start: int, end: int, *, in_row: bool) -> _Piece:
        if in_row:
            return _Piece(start, end, " ", _ROW_BREAK)
        rest = end
        while rest < len(self._text) and self._text[rest] in " \t":
            rest += 1
        if rest < len(self._text):
            return _Piece(start, end, "  " if self._text[rest] == "\n" else "  \n")
        return _Piece(start, end, "") if self._final else _Piece(start, None)

    def _close(self, name: str, start: int, end: int) -> int | None:
        """Where it ends; -1 if nowhere, None if that is not known yet."""
        if start < self._open_until.get(name, 0):
            return -1
        text = self._text
        limit, known = len(text), self._final
        if name not in {"table", "pre"}:
            first, last = self._paragraph
            if not first <= start <= last:
                found = _PARAGRAPH_END.search(text, start)
                last = found.start() if found else len(text)
                self._paragraph = (start, last)
            limit, known = last, known or last < len(text)
        if name == "table":
            depth = 1
            for tag in _TABLE_TAG.finditer(text, end):
                depth += -1 if tag[1] else 1
                if not depth:
                    return tag.end()
        elif name.startswith("`"):
            for run in _TICKS.finditer(text, end, limit):
                if len(run[0]) == len(name):
                    return run.end() if known or run.end() < len(text) else None
        else:
            closing = re.compile(rf"</{name}\s*>", re.IGNORECASE).search(text, end, limit)
            if closing is not None:
                return closing.end()
        if not known:
            return None
        self._open_until[name] = limit
        return -1


def render(value: str) -> tuple[str, tuple[Mark, ...]]:
    """A complete response."""
    return HostedText().feed(value, final=True)


# ------------------------------------------------------------------ for clients


def plain_marks(marks: Sequence[Mark]) -> list[list[Any]]:
    """For JSON; ``as_marks`` reads them back."""
    return [
        [mark.start, mark.end, mark.title, mark.key]
        + ([mark.shown] if mark.shown is not None else [])
        for mark in marks
    ]


def shifted(marks: Sequence[Mark], by: int) -> tuple[Mark, ...]:
    """The marks after the text got longer, or lost its beginning."""
    return tuple(
        replace(mark, start=max(0, mark.start + by), end=mark.end + by)
        for mark in marks
        # Half a tag is not the tag.
        if mark.end + by > 0 and (mark.shown is None or mark.start + by >= 0)
    )


def shorten_panels(
    text: str, marks: Sequence[Mark], limit: int, chars: int = _SHORT_PANEL_CHARS
) -> tuple[str, tuple[Mark, ...]]:
    """Keep only ``chars`` of panels, oldest first, until ``text`` fits if it can.

    With 0 nothing is left of them, nor of status lines.
    """
    size = len(text.encode())
    if size <= limit:
        return text, tuple(marks)
    parts, kept, at, gone = [], [], 0, 0
    for mark in marks:
        start, end = mark.start, mark.end
        keep = end
        if size > limit and mark.shown is None and (mark.title is not None or not chars):
            keep = min(end, start + chars)
            size -= len(text[keep:end].encode())
        parts.append(text[at:keep])
        at = end
        if keep > start:
            kept.append(replace(mark, start=start - gone, end=keep - gone))
        gone += end - keep
    return "".join([*parts, text[at:]]), tuple(kept)


def as_marks(value: Any, length: int) -> tuple[Mark, ...]:
    """Marks read back from a saved chat or an event; anything odd is left out."""
    found: list[Mark] = []
    for item in value if isinstance(value, (list, tuple)) else ():
        if not isinstance(item, (list, tuple)) or len(item) not in {4, 5}:
            continue
        start, end, title, key = item[:4]
        shown = item[4] if len(item) == 5 else None
        last = found[-1].end if found else 0
        if (
            isinstance(start, int)
            and isinstance(end, int)
            and last <= start < end <= length
            and (title is None or isinstance(title, str))
            and isinstance(key, str)
            and (len(item) == 4 or isinstance(shown, str))
        ):
            found.append(Mark(start, end, title, key, shown))
    return tuple(found)


def as_shown(
    text: str,
    marks: Sequence[Mark],
    *,
    plain: bool = False,
    row_breaks: bool = False,
    answer_only: bool = False,
) -> str:
    """``text`` for people: Markdown in place of the HTML in the answer.

    ``plain`` is for a place that prints the Markdown instead of rendering it. With
    ``row_breaks`` the rows of Markdown tables keep their ``<br>``.
    """
    parts, at = [], 0
    for mark in marks:
        parts.append(text[at : mark.start])
        at = mark.end
        if mark.shown is None:
            shown = "" if answer_only else text[mark.start : mark.end]
        elif row_breaks and mark.key == _ROW_BREAK:
            shown = text[mark.start : mark.end]
        elif plain:
            shown = mark.shown if mark.key == _REFERENCE else _without_references(mark.shown)
        else:
            shown = mark.shown if mark.key != _REFERENCE else text[mark.start : mark.end]
        parts.append(shown)
    return "".join([*parts, text[at:]])


def answer_of(text: str, marks: Sequence[Mark]) -> str:
    """Only the answer, as Markdown for an editor: without status lines and panels."""
    return as_shown(text, marks, row_breaks=True, answer_only=True)


class GrowingText:
    """A text as it arrives, as it is shown where only ``limit`` bytes are.

    The output of tools is shortened first, then left out; the answer comes last. ``copied``
    is for a text that goes to the clipboard, not to the screen.
    """

    def __init__(self, limit: int, *, copied: bool = False) -> None:
        self._limit = limit
        self._copied = copied
        self._text = ""
        self._marks: tuple[Mark, ...] = ()

    def add(self, text: str, marks: Sequence[Mark] = ()) -> str:
        self._marks += shifted(marks, len(self._text))
        self._text += text
        if not self._marks:
            self._text = self._text[: self._limit + 1]
            return self._text
        short, left = self._text, self._marks
        for chars in (_SHORT_PANEL_CHARS, 1_000, 0):
            short, left = shorten_panels(short, left, self._limit, chars)
        shown = as_shown(short, left, plain=self._copied, row_breaks=self._copied)
        return shown if short is self._text or self._copied else f"{shown}\n\n{_SHORTENED}"


def status_lines(text: str, marks: Sequence[Mark]) -> Iterator[str]:
    for mark in marks:
        if (
            mark.title is None
            and mark.shown is None
            and (line := text[mark.start : mark.end].strip())
        ):
            yield line


def panels(text: str, marks: Sequence[Mark]) -> Iterator[tuple[str, str, str]]:
    """Key, title and output of every panel."""
    for mark in marks:
        if mark.title is not None:
            output = text[mark.start : mark.end].strip("\n").removeprefix(mark.title)
            yield mark.key, mark.title or "Tool output", output.strip("\n")


def event_marks(event: dict[str, Any]) -> tuple[Mark, ...]:
    return as_marks(event.get("marks"), len(str(event.get("data") or "")))


def event_as_shown(event: dict[str, Any]) -> str:
    """The text of an event, for a place that prints it."""
    return as_shown(str(event.get("data") or ""), event_marks(event), plain=True)


def message_as_shown(message: Any, *, row_breaks: bool = False) -> str:
    """The content of a saved message, for a place that prints it."""
    return as_shown(str(message.content), message_marks(message), plain=True, row_breaks=row_breaks)


def message_marks(message: Any) -> tuple[Mark, ...]:
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return ()
    return as_marks(
        (getattr(message, "additional_kwargs", None) or {}).get(MARKS_KEY), len(content)
    )


__all__ = [
    "MARKS_KEY",
    "GrowingText",
    "HostedText",
    "Mark",
    "answer_of",
    "as_marks",
    "as_shown",
    "clean",
    "event_as_shown",
    "event_marks",
    "message_as_shown",
    "message_marks",
    "panels",
    "plain_marks",
    "render",
    "shifted",
    "shorten_panels",
    "status_lines",
    "to_markdown",
]
