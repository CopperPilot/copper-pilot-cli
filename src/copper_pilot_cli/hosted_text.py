"""Takes a hosted response apart: the answer, and what the service put between it.

The service writes its own HTML into the same string as the answer: status lines, the
output of its tools in panels, and pictures. Each has one exact form (``_BLOCKS``). Only
these, outside code, are taken out and converted. All the rest is the answer and is kept as
the agent wrote it: net names, tables, code and the HTML it may contain. When in doubt, text
is the answer: of a block that is never closed only the tags are left out. But a response that
was cut off is sent again when the turn is resumed, so there such a block is left out.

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
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from functools import cache
from html.entities import html5
from itertools import islice
from typing import Any, NamedTuple

from markdownify import MarkdownConverter

# ``AIMessage.additional_kwargs``: the marks of the message's content.
MARKS_KEY = "copper_marks"
# And the panels of its turn in the order they came, if some never came with the response:
# those as ``panels`` gives them, of the others the key.
PANELS_KEY = "copper_panels"
# The answer and everything else have a budget of their own, in bytes.
MAX_TEXT_BYTES = 1024 * 1024
# The service reports its own failures in a panel of this title. That is for the user to
# read, not the output of a tool.
_ERROR_TITLE = "Error"
# More than any client is shown of one.
_SHORT_PANEL_CHARS = 8_000

_TERMINAL_ESCAPE = re.compile(r"\x1b(?:\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_OPEN_ESCAPE = re.compile(r"\x1b(?:\][^\x07]{0,4000}|\[[0-?]*[ -/]*)?\Z")
_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_DETAILS_TAG = re.compile(r"<(/?)details\b[^<>]*>", re.IGNORECASE)
# Code within a line, and a character that is not markup because of the backslash.
_CODE = re.compile(r"\\[\\`<&]|`+|<(code|pre)(?:\s[^<>]*)?>", re.IGNORECASE)
# What may be shown as something else.
_SPECIAL = re.compile(
    r"(?P<reference>&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});)"
    r"|<(?:(?P<br>br)\s*/?|(?P<tag>strong|table|em|b|i|a)(?P<attributes>\s[^<>]*)?)>",
    re.IGNORECASE,
)
_TABLE_TAG = re.compile(r"<(/?)table\b[^<>]*>", re.IGNORECASE)
# What a line in a list or a quote begins with.
_CONTAINERS = re.compile(r"(?:[ \t]|>|[-*+](?=[ \t])|\d{1,9}[.)](?=[ \t]))*")
# How many pieces of HTML one answer may have converted; any more stay as they are.
_MAX_CONVERTED = 2_000
# ``Mark.key`` of a character reference.
_REFERENCE = "reference"
# And of a line break in a row of a Markdown table. Markdown has no other way to write it, so
# the tag stays where the Markdown goes on to another program; the terminal shows a space.
_ROW_BREAK = "row"
# Takes the place of code while the HTML around it is looked at.
_HELD = "\ue000"
# In ``Mark.shown``: characters that would be markup. Rendered Markdown needs the reference.
_LT, _AMP = "\ue001", "\ue002"
# ``[name]: address "title"``. Without a tag, and not a footnote, which goes on as a paragraph.
_DEFINITION = re.compile(
    r"\[(?!\^)[^\[\]]+\]:[ \t]*[^\s<]+([ \t]+(\"[^\"<]*\"|'[^'<]*'|\([^()<]*\)))?[ \t]*"
)
# No markup of any kind begins before this.
_MAYBE_MARKUP = re.compile(r"<(?=[A-Za-z]|\Z)|&(?=[#A-Za-z]|\Z)")
# From here on, blocks are only looked for again when a good part of the text is new.
_LONG_BLOCK = 16 * 1024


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
_OPENING = re.compile(
    "|".join(("^" if block.begins_line else "") + re.escape(block.opening) for block in _BLOCKS),
    re.MULTILINE,
)
# Right after another block, or where the text begins.
_OPENING_HERE = re.compile("|".join(re.escape(block.opening) for block in _BLOCKS))
# A status line is a paragraph: it cannot be closed after one of these.
_LINE_OPEN = re.compile(rf"{_OPENING.pattern}|<[pP][\s>]", re.MULTILINE)
_LINE_ENDS = re.compile(r"[ \t]*\n")
_TEXT_ENDS = re.compile(r"[ \t]*(?:\n|\Z)")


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
    """A part of the answer, and what is shown instead if that is something else."""

    source: str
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
    """For HTML in an answer: text that looks like markup must not become markup."""

    def escape(self, text: str, parent_tags: Any) -> str:
        text = super().escape(text, parent_tags)  # ty: ignore[missing-attribute]
        return re.sub(r"<(?=[A-Za-z/!?])", _LT, re.sub(r"&(?=#?\w+;)", _AMP, text))


def clip(text: str, limit: int) -> str:
    """At most ``limit`` bytes of UTF-8, and a note when that is not all."""
    if len(text) * 4 <= limit or len(data := text.encode()) <= limit:
        return text
    cut = data[: max(0, limit)].decode(errors="ignore")
    return f"{cut}\n[truncated]" if cut else ""


# --------------------------------------------------------------- the answer's Markdown


@cache
def _parser() -> Any:
    from markdown_it import MarkdownIt  # noqa: PLC0415 - only when there is an answer

    # Whether a line is a link definition may depend on the next line, except with our rule.
    parser = MarkdownIt("commonmark").enable("table").disable("reference")
    parser.block.ruler.before("paragraph", "definition", _definition)
    return parser


def _definition(state: Any, line: int, _last: int, silent: bool) -> bool:  # noqa: FBT001
    """A link definition in one line: indented lines after it are code, not its text."""
    begin = state.bMarks[line] + state.tShift[line]
    if silent or not _DEFINITION.fullmatch(state.src, begin, state.eMarks[line]):
        return False
    state.line = line + 1
    state.push("inline", "", 0).map = [line, line + 1]
    return True


def _parse(text: str) -> list[Any]:
    """The blocks of ``text``, nested ones too, with the lines they are on."""
    tokens: list[Any] = []
    parser = _parser()
    parser.block.parse(text, parser, {}, tokens)
    return tokens


def _blocks(text: str) -> list[int]:
    """Where its Markdown blocks begin. Each can be read without the others."""
    lines = _line_starts(text)
    starts = {lines[token.map[0]] for token in _parse(text) if token.map and not token.level}
    return [0, *sorted(starts)[1:]]


def _line_starts(text: str) -> list[int]:
    return [0, *(found.end() for found in re.finditer("\n", text)), len(text)]


def _open_fence(text: str) -> str:
    """The fence of the code block that a line after ``text`` would be in."""
    if "```" not in text and "~~~" not in text:
        return ""
    tokens = _parse(text + "x\n")
    inside = tokens and tokens[-1].type == "fence" and tokens[-1].map[1] > text.count("\n")
    return tokens[-1].markup if inside else ""


def _pieces(block: str, *, apart: bool, more: bool, most: int) -> Iterator[_Piece]:
    """One Markdown block: its code as it is, its simple HTML as Markdown.

    ``apart``: after a blank line or nothing. ``more``: another block follows.
    ``most``: how many pieces may be shown as something else.
    """
    lines = _line_starts(block)
    content = len(block.rstrip())
    at = table_end = 0
    for token in _parse(block):
        if not token.map or token.map[0] < table_end:
            continue
        first, last = token.map
        parts = [(first, last)]
        if token.type == "table_open":
            parts, table_end = [(line, line + 1) for line in range(first, last)], last
        elif token.type not in {"inline", "html_block"}:
            continue  # code, or something with blocks of its own
        for first, last in parts if most else ():
            begin, end = lines[first], lines[last]
            if not _MAYBE_MARKUP.search(block, begin, end):
                continue
            text = _Text(
                block[begin:end],
                row=last <= table_end,
                follows=more or end < content,
                apart=_is_blank(block[lines[first - 1] : begin]) if first else apart,
                apart_after=last + 1 < len(lines) and _is_blank(block[end : lines[last + 1]]),
            )
            for start, stop, shown, key in islice(text.replacements(), most):
                most -= 1
                if begin + start > at:
                    yield _Piece(block[at : begin + start])
                at = begin + stop
                yield _Piece(block[begin + start : at], shown, key)
    if at < len(block):
        yield _Piece(block[at:])


def _is_blank(line: str) -> bool:
    """Also in a quote."""
    return bool(line) and not line.strip("> \t\n")


class _Text:
    """Lines of a block that are not a code block; finds the HTML that is not in code."""

    def __init__(
        self, text: str, *, row: bool, follows: bool, apart: bool, apart_after: bool
    ) -> None:
        self._text = text
        self._row = row  # of a Markdown table
        self._follows = follows  # something comes after these lines
        self._apart = apart  # a blank line, or nothing, comes before them
        self._apart_after = apart_after
        # Something that is not closed is looked for once, not for every opening.
        self._unclosed: set[str] = set()
        self._held: list[tuple[int, int]] = []  # goes through a conversion as it is
        parts, at = [], 0
        for start, end, held in self._code():
            parts += [text[at:start], _HELD * (end - start)]
            at = end
            if held:
                self._held.append((start, end))
        # The text with code made invisible; positions are the same.
        self._visible = "".join([*parts, text[at:]])

    def _code(self) -> Iterator[tuple[int, int, bool]]:
        """Code, and single characters that a backslash makes plain."""
        runs: dict[int, list[int]] = {}
        for run in reversed([*re.finditer("`+", self._text)]):
            runs.setdefault(len(run[0]), []).append(run.start())
        at = 0
        while (found := _CODE.search(self._text, at)) is not None:
            start, at = found.span()
            if found[0][0] == "\\":
                yield start, at, True
            elif found[1]:
                close = self._closing(found[1].lower(), self._text, at)
                if close is not None:
                    yield start, close, False
                    at = close
            else:
                size = at - start
                closing = runs.get(size, [])
                while closing and closing[-1] < at:
                    closing.pop()
                if closing:
                    at = closing.pop() + size
                    yield start, at, True

    def _closing(self, name: str, text: str, at: int) -> int | None:
        if name in self._unclosed:
            return None
        depth = 1
        for tag in re.compile(rf"<(/?){name}(?:\s[^<>]*)?>", re.IGNORECASE).finditer(text, at):
            depth += -1 if tag[1] else name == "table"
            if not depth:
                return tag.end()
        self._unclosed.add(name)
        return None

    def replacements(self) -> Iterator[tuple[int, int, str, str]]:
        """Start, end, what to show and ``Mark.key``."""
        at = 0
        while (found := _SPECIAL.search(self._visible, at)) is not None:
            start, at = found.span()
            if reference := found["reference"]:
                if reference[1] == "#" or reference[1:] in html5:
                    shown = clean(html.unescape(reference)).replace("\xa0", " ")
                    yield start, at, shown, _REFERENCE
                continue
            if found["br"]:
                yield start, at, *self._line_break(at)
                continue
            name = found["tag"].lower()
            if name == "a" and "href" not in (found["attributes"] or "").lower():
                continue
            if name == "table" and self._row:
                continue
            close = self._closing(name, self._visible, at)
            if close is None:
                continue
            prefix = self._prefix(start)
            if name != "table" and ">" not in prefix:
                prefix = ""  # a paragraph goes on without it
            shown = self._converted(start, close, prefix)
            if shown is None:
                at = close
                continue
            if name == "table":
                if "|" not in shown:
                    continue
                shown = self._paragraph(start, close, shown, prefix)
            elif self._row:
                shown = re.sub(r"\s*\n\s*", " ", shown)
            at = close
            yield start, close, shown, ""

    def _line_break(self, at: int) -> tuple[str, str]:
        if self._row:
            return " ", _ROW_BREAK
        while at < len(self._text) and self._text[at] in " \t":
            at += 1
        last = at == len(self._text) or self._text.endswith("\n") and at == len(self._text) - 1
        if last and not self._follows:
            return "", ""
        return "  " if self._text[at : at + 1] == "\n" else "  \n", ""

    def _converted(self, start: int, close: int, prefix: str) -> str | None:
        """That HTML as Markdown; None if it has to stay HTML."""
        code, parts, at = [], [], start
        for begin, end in self._held[bisect_left(self._held, (start, 0)) :]:
            if end > close:
                break
            parts += [self._text[at:begin], _HELD]
            code.append(self._text[begin:end])
            at = end
        source = "".join([*parts, self._text[at:close]])
        if source.count(_HELD) != len(code) or _LT in source or _AMP in source:
            return None
        if ">" in prefix:  # lines in a quote
            source = re.sub(r"\n[ \t]*(?:>[ \t]?)+", "\n", source)
        try:
            converter = _AnswerConverter(escape_asterisks=False, escape_underscores=False)
            first, *rest = clean(converter.convert(_SCRIPT.sub("", source))).split(_HELD)
        except RecursionError:  # nested too deep
            return None
        if len(rest) != len(code) or len(first) + sum(map(len, rest)) > 2 * len(source) + 1_000:
            return None  # or it has many empty columns
        shown = first + "".join(span + text for span, text in zip(code, rest, strict=True))
        return shown.strip("\n").replace("\n", f"\n{prefix}") if "\n" in shown else shown

    def _prefix(self, at: int) -> str:
        """What a new line needs to be in the same list and quote as the one at ``at``."""
        found = _CONTAINERS.match(self._text, self._text.rfind("\n", 0, at) + 1, at)
        return re.sub(r"[^>\t ]", " ", found[0]) if found else ""

    def _paragraph(self, start: int, close: int, shown: str, prefix: str) -> str:
        """A table with a blank line before and after it."""
        line = self._text.rfind("\n", 0, start) + 1
        blank = prefix.rstrip()
        before = self._text[line:start]
        if len(before) > len(prefix):  # text in the same line
            shown = f"\n{blank}\n{prefix}{shown}"
        elif before == prefix:  # else it is the first thing in a list item
            above = self._text[self._text.rfind("\n", 0, max(0, line - 1)) + 1 : line]
            if not (_is_blank(above) if line else self._apart):
                shown = f"\n{prefix}{shown}"
        after, newline, rest = self._text[close:].partition("\n")
        if after.strip():
            return f"{shown}\n{blank}\n{prefix}"
        if rest:
            apart = _is_blank(rest.partition("\n")[0] + "\n")
        else:
            apart = self._apart_after or not self._follows
        return shown if apart else f"{shown}\n{blank}" + "\n" * (not newline)


class HostedText:
    """One response, fed in pieces; what comes back only ever grows.

    The answer is read in whole Markdown blocks: a paragraph, a list, a table. What a block
    is never depends on a later one, so it makes no difference how the response was cut. Up
    to the first tag or reference a block is shown as it is, so that much of it comes at once.
    """

    def __init__(self, *, block_bytes: int = MAX_TEXT_BYTES) -> None:
        self._block_bytes = block_bytes
        self._left = {"answer": MAX_TEXT_BYTES, "blocks": MAX_TEXT_BYTES}
        self._raw = ""  # may be the beginning of an escape sequence
        self._held = ""  # from the beginning of a block that is not complete
        self._ahead = 0  # how much of that was written
        self._apart = True  # a blank line, or nothing, comes before it
        self._looked = 0  # how much of it there was the last time
        self._blank = ""  # from the last line break: only written when something follows
        self._started = self._answered = self._after_block = False
        self._converted = 0
        self._text = ""
        self._marks: list[Mark] = []

    def feed(
        self, value: str, *, final: bool = False, cut_off: bool = False
    ) -> tuple[str, tuple[Mark, ...]]:
        """What can be written now. With ``final``, that is all the rest.

        ``cut_off``: it ends here, but it is not the whole response.
        """
        self._raw += value
        cut = None if final else _OPEN_ESCAPE.search(self._raw)
        end = cut.start() if cut else len(self._raw)
        new = clean(self._raw[:end])
        text = self._held + new
        self._raw = self._raw[end:]
        # Nothing is decided in the middle of a line, or as long as there is no markup.
        ready = "\n" in new and _MAYBE_MARKUP.search(text, self._ahead)
        if final or (ready and not _LONG_BLOCK < len(text) < self._looked * 1.3):
            text = text[self._take(text, final, cut_off) :]
            self._looked = len(text)
        self._held = text
        self._write_ahead(text)
        written, marks = self._text, tuple(self._marks)
        self._text, self._marks = "", []
        return written, marks

    # --------------------------------------------------------------- reading

    def _take(self, text: str, final: bool, cut_off: bool) -> int:  # noqa: FBT001
        at = 0
        while at < len(text):
            if found := _OPENING_HERE.match(text, at):
                block = next(item for item in _BLOCKS if item.opening == found[0])
                close = self._block_end(text, at, block, final and not cut_off)
                if close is None:
                    return len(text) if final else at
                if close == at:
                    at = self._without_tags(text, at, block)
                    continue
                self._write_block(text[at:close], block)
                at = close
                continue
            end, known = self._answer_end(text, at, final)
            part = text[at:end]
            # Whether a line begins a block is known when the line is complete.
            starts = _blocks(part if known else part[: part.rfind("\n") + 1])
            ends = [*starts[1:], len(part)] if known else starts[1:]
            for start, stop in zip(starts, ends, strict=False):
                self._write_answer(part[start:stop], more=stop < len(part))
                at += stop - start
            if not known:
                return at
        return at

    def _answer_end(self, text: str, at: int, final: bool) -> tuple[int, bool]:  # noqa: FBT001
        """Where the service's next markup begins, and whether that is certain."""
        begin = at
        while found := _OPENING.search(text, at):
            fence = _open_fence(text[begin : found.start()])
            if not fence:
                return found.start(), True
            # An example in the code, or the code was never finished: that is only known
            # once the code block ends.
            line = rf"^ {{0,3}}{fence[0]}{{{len(fence)},}}[ \t]*{'$' if final else chr(10)}"
            close = re.compile(line, re.MULTILINE).search(text, found.end())
            if close is None:
                return found.start(), final
            begin = at = close.end()
        return len(text), final

    def _block_end(self, text: str, start: int, block: _Block, final: bool) -> int | None:  # noqa: FBT001
        """None: not known yet. ``start``: it is never closed."""
        begin = start + len(block.opening)
        if not block.title:
            found = (_LINE_OPEN if block.begins_line else _OPENING).search(text, begin)
            limit = found.start() if found else len(text)
            close = text.find(block.closing, begin, limit)
            if close >= 0:
                return close + len(block.closing)
            if not found and not final:
                return None
            # What can be read of a picture is part of the answer anyway.
            return start if block.begins_line else limit
        # Panels never hold another one, but may hold details of their own.
        following = text.find("\n" + block.opening, begin)
        limit = following + 1 if following >= 0 else len(text)
        line_ends = _TEXT_ENDS if final else _LINE_ENDS
        depth, first = 1, None
        for tag in _DETAILS_TAG.finditer(text, begin, limit):
            at = tag.end()
            if not tag[1]:
                depth += 1
                continue
            # A panel is closed at the end of a line: its text may have such a tag too.
            ends_line = line_ends.match(text, at) is not None
            if depth == 1 and ends_line:
                return at
            if first is None and (depth == 1 or ends_line):
                first = at
            depth = max(1, depth - 1)
        if following < 0 and not final:
            return None
        # With ``first`` the text has an opening tag too many, or something follows in the line.
        return start if first is None else first

    def _without_tags(self, text: str, start: int, block: _Block) -> int:
        """Of a block that is never closed: where its text begins, which is the answer's."""
        begin = start + len(block.opening)
        self._apart = True
        if not block.title:
            return begin
        found = _OPENING.search(text, begin)
        name, tag, _ = text[begin : found.start() if found else len(text)].partition("</summary>")
        if not tag:
            return begin
        self._answer(f"{' '.join(html.unescape(name).split())}\n")
        return begin + len(name) + len(tag)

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

    def _write_ahead(self, text: str) -> None:
        """What comes before any markup."""
        markup = _MAYBE_MARKUP.search(text, self._ahead)
        end = markup.start() if markup else len(text)
        self._answer(text[self._ahead : end])
        self._ahead = end

    def _write_answer(self, block: str, *, more: bool) -> None:
        """One Markdown block."""
        if self._ahead < len(block):
            self._write_ahead(block)
        ahead, self._ahead = self._ahead, max(0, self._ahead - len(block))
        apart, self._apart = self._apart, _is_blank(block[block.rfind("\n", 0, -1) + 1 :])
        if ahead >= len(block):
            return
        at, room = 0, _MAX_CONVERTED - self._converted
        for piece in _pieces(block, apart=apart, more=more, most=room):
            begin, at = at, at + len(piece.source)
            self._answer(piece.source[max(0, ahead - begin) :])
            # There may have been no room for it.
            if piece.shown is not None and self._text.endswith(piece.source):
                end = len(self._text)
                start = end - len(piece.source)
                self._marks.append(Mark(start, end, None, piece.key, piece.shown))
                self._converted += 1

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
        self._started = self._after_block = self._apart = True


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
    """Keep only ``chars`` of panels, oldest first, until ``text`` fits if it can."""
    size = len(text.encode())
    if size <= limit:
        return text, tuple(marks)
    parts, kept, at, gone = [], [], 0, 0
    for mark in marks:
        start, end = mark.start, mark.end
        keep = end
        if size > limit and mark.title is not None:
            keep = min(end, start + chars)
            size -= len(text[keep:end].encode())
        parts.append(text[at:keep])
        at = end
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
            shown = mark.shown.replace(_LT, "<").replace(_AMP, "&")
        elif mark.key == _REFERENCE:
            shown = text[mark.start : mark.end]
        else:
            shown = mark.shown.replace(_LT, "&lt;").replace(_AMP, "&amp;")
        parts.append(shown)
    return "".join([*parts, text[at:]])


def answer_of(text: str, marks: Sequence[Mark]) -> str:
    """Only the answer, as Markdown for an editor: without status lines and panels."""
    return as_shown(text, marks, row_breaks=True, answer_only=True)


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
    """The text of an event, for a place that prints it. The output of tools is not in it.

    Of a status, its lines and the titles of its panels are.
    """
    text, marks = str(event.get("data") or ""), event_marks(event)
    shown = as_shown(text, marks, plain=True, answer_only=True)
    if event.get("type") == "copper.text":
        return shown
    titles = (title for _, title, _ in panels(text, marks))
    return "\n".join(part for part in (*status_lines(text, marks), *titles, shown) if part)


def event_for_json(event: dict[str, Any]) -> dict[str, Any]:
    """``data`` without marks; what tools had put into the answer is in ``panels``."""
    if not event.get("marks"):
        return event
    plain = {key: value for key, value in event.items() if key != "marks"}
    text, marks = str(event.get("data") or ""), event_marks(event)
    if event.get("type") != "copper.text":
        return plain | {"data": as_shown(text, marks, plain=True)}
    found = [
        dict(zip(("id", "title", "output"), item, strict=True)) for item in panels(text, marks)
    ]
    return plain | {"data": event_as_shown(event)} | ({"panels": found} if found else {})


def message_as_shown(message: Any, *, row_breaks: bool = False) -> str:
    """The answer in a saved message, for a place that prints it."""
    text, marks = str(message.content), message_marks(message)
    return as_shown(text, marks, plain=True, row_breaks=row_breaks, answer_only=True)


def message_marks(message: Any) -> tuple[Mark, ...]:
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return ()
    return as_marks(
        (getattr(message, "additional_kwargs", None) or {}).get(MARKS_KEY), len(content)
    )


def message_panels(message: Any) -> list[tuple[str, str, str]]:
    """Every panel of the turn a saved message is from."""
    own = list(panels(str(message.content), message_marks(message)))
    kept = (getattr(message, "additional_kwargs", None) or {}).get(PANELS_KEY)
    found = []
    for item in kept if isinstance(kept, (list, tuple)) else ():
        if isinstance(item, (list, tuple)) and len(item) == 3:
            found.append((str(item[0]), str(item[1]), str(item[2])))
        elif isinstance(item, (list, tuple)) and len(item) == 1:
            found += [panel for panel in own if panel[0] == item[0]]
    return [*found, *(panel for panel in own if panel not in found)]


def titles_of(message: Any) -> str:
    """What was done, for a place that prints a message without an answer."""
    return "\n".join(title for _, title, _ in message_panels(message))


__all__ = [
    "MARKS_KEY",
    "PANELS_KEY",
    "HostedText",
    "Mark",
    "answer_of",
    "as_marks",
    "as_shown",
    "clean",
    "event_as_shown",
    "event_for_json",
    "event_marks",
    "message_as_shown",
    "message_marks",
    "message_panels",
    "panels",
    "plain_marks",
    "render",
    "shifted",
    "shorten_panels",
    "status_lines",
    "titles_of",
    "to_markdown",
]
