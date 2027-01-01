"""The text of a hosted frame as Markdown, and which parts of it are not the answer.

The service writes three things into one string: the answer in Markdown, status lines
(``<p class="tool-call">``) and the output of its own tools in panels
(``<details class='tool-call'>``). Only the HTML is converted here. The Markdown around it
stays as it was written: net names, tables and code must not be escaped or reflowed.

``Mark`` says where the converted status lines and panels are, for clients that show them
apart from the answer. The text itself keeps them, as the model reads them in the history.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from markdownify import markdownify

# ``AIMessage.additional_kwargs``: the marks of the message's content.
MARKS_KEY = "copper_marks"
# The service reports its own failures in a panel of this title. That is for the user to
# read, not the output of a tool.
_ERROR_TITLE = "Error"

_TERMINAL_ESCAPE = re.compile(r"\x1b(?:\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_HOSTED = re.compile(r"<(details|p)\b[^>]*\bclass=(['\"])tool-call\2[^>]*>", re.IGNORECASE)
_SUMMARY = re.compile(r"<summary\b[^>]*>(.*?)</summary>", re.IGNORECASE | re.DOTALL)

_BLOCKS = (
    "article|blockquote|center|dd|details|div|dl|dt|figure|footer|form|h[1-6]|header|li|main|nav|"
    "ol|p|pre|section|summary|table|tbody|td|tfoot|th|thead|tr|ul"
)
_INLINE = (
    "a|abbr|b|big|cite|code|del|dfn|em|font|i|ins|kbd|label|mark|q|s|samp|small|span|strike|"
    "strong|sub|sup|tt|u|var"
)
# What is left alone comes first: fenced code (an open fence runs to the end) and code spans.
_PART = re.compile(
    r"(?P<code>^[ \t]*(?P<fence>`{3,}|~{3,})[^`\n]*(?:\n.*?(?:^[ \t]*(?P=fence)[`~]*[ \t]*$|\Z)|\Z)"
    r"|(?<!`)(?P<ticks>`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)(?P=ticks)(?!`))"
    r"|<(?P<drop>script|style)\b[^>]*>.*?</(?P=drop)\s*>"
    r"|<(?P<void>br|hr|img)(?=[\s/>])[^>]*>\n?"
    rf"|<(?P<block>{_BLOCKS})(?=[\s/>])[^>]*>"
    rf"|<(?P<inline>{_INLINE})(?=[\s/>])[^>]*>",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class Mark:
    """``text[start:end]`` is a status line, or with a title the output of a tool."""

    start: int
    end: int
    title: str | None = None


def clean(text: str) -> str:
    """Without terminal escape sequences and control characters."""
    text = _TERMINAL_ESCAPE.sub("", text)
    return "".join(character for character in text if character in "\n\t" or ord(character) >= 32)


def _converted(source: str, *, inline: bool = False) -> str:
    source = re.sub(
        r"<(script|style)\b[^>]*>.*?</\1\s*>", "", source, flags=re.IGNORECASE | re.DOTALL
    )
    text = markdownify(
        source,
        escape_asterisks=False,
        escape_underscores=False,
        strip_document=None if inline else "strip",
    )
    return clean(text) if inline else clean(text).strip()


def _closed(text: str, tag: str, start: int, end: int) -> int | None:
    """Where the element whose opening tag ends at ``start`` is over."""
    depth = 1
    for found in re.compile(rf"<(/?){tag}(?=[\s/>])[^>]*>", re.IGNORECASE).finditer(
        text, start, end
    ):
        depth += -1 if found[1] else 1
        if not depth:
            return found.end()
    return None


class _Writer:
    def __init__(self) -> None:
        self.text = ""
        self.marks: list[Mark] = []
        self._apart = False

    def write(self, text: str) -> None:
        if self._apart:
            text = text.lstrip("\n") if text.strip() else ""
            if not text:
                return
            self.text += "\n\n"
            self._apart = False
        self.text += text

    def block(self, text: str, title: str | None = None, *, mark: bool = False) -> None:
        """A paragraph of its own."""
        if not text:
            return
        # Never into the last mark: marked text has no newline at its end.
        self.text = self.text.rstrip("\n")
        if self.text:
            self.text += "\n\n"
        if mark:
            self.marks.append(Mark(len(self.text), len(self.text) + len(text), title))
        self.text += text
        self._apart = True


def _markdown(text: str, out: _Writer) -> None:
    """Markdown with some HTML in it: only elements that are whole are converted."""
    at = 0
    while (found := _PART.search(text, at)) is not None:
        begin, end = found.span()
        if found["code"] is not None:
            out.write(text[at:end])
        elif found["drop"] is not None:
            out.write(text[at:begin])
        elif found["void"] is not None:
            line = text.rfind("\n", 0, begin) + 1
            if text[line:begin].lstrip().startswith("|"):
                out.write(text[at:end])  # the only way to break a line in a table
            else:
                out.write(text[at:begin])
                kind = found["void"].lower()
                if kind == "br":
                    out.write("  \n")
                elif kind == "hr":
                    out.block("---")
                else:
                    out.write(_converted(found[0], inline=True) + "\n" * found[0].endswith("\n"))
        else:
            inline = found["inline"] is not None
            paragraph = text.find("\n\n", end) if inline else -1
            close = _closed(
                text,
                found["inline"] if inline else found["block"],
                end,
                len(text) if paragraph < 0 else paragraph,
            )
            if close is None:
                out.write(text[at:end])  # a placeholder, a template argument, a stray tag
            else:
                out.write(text[at:begin])
                end = close
                if inline:
                    out.write(_converted(text[begin:end], inline=True))
                else:
                    out.block(_converted(text[begin:end]))
        at = end
    out.write(text[at:])


def _hosted(text: str, out: _Writer) -> None:
    """Status lines and panels first: what is in them must not open or close anything."""
    at = 0
    while (found := _HOSTED.search(text, at)) is not None:
        tag = found[1].lower()
        end = _closed(text, tag, found.end(), len(text))
        if end is None:
            break
        _markdown(text[at : found.start()], out)
        source = text[found.start() : end]
        name = None
        if tag == "details":
            title = _SUMMARY.search(source)
            name = " ".join(html.unescape(title[1]).split()) if title is not None else ""
        out.block(_converted(source), name, mark=name != _ERROR_TITLE)
        at = end
    _markdown(text[at:], out)


def render(value: str) -> tuple[str, tuple[Mark, ...]]:
    """``value`` as Markdown that is safe to print, and the marks in it."""
    value = clean(value)
    out = _Writer()
    _hosted(value, out)
    text = out.text
    leading = len(text) - len(text.lstrip())
    text = text.strip()
    return text, tuple(
        Mark(mark.start - leading, mark.end - leading, mark.title) for mark in out.marks
    )


def clip_marks(marks: Sequence[Mark], full: int, kept: int) -> tuple[Mark, ...]:
    """The marks of a text of length ``full`` after it was cut to ``kept``."""
    if kept >= full:
        return tuple(marks)
    return tuple(
        Mark(mark.start, kept if mark.end == full else min(mark.end, kept), mark.title)
        for mark in marks
        if mark.start < kept
    )


# ------------------------------------------------------------------ for clients


def as_marks(value: Any, length: int) -> tuple[Mark, ...]:
    """Marks read back from a saved chat or an event; anything odd is left out."""
    found: list[Mark] = []
    for item in value if isinstance(value, (list, tuple)) else ():
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        start, end, title = item
        last = found[-1].end if found else 0
        if (
            isinstance(start, int)
            and isinstance(end, int)
            and last <= start < end <= length
            and (title is None or isinstance(title, str))
        ):
            found.append(Mark(start, end, title))
    return tuple(found)


def answer_of(text: str, marks: Sequence[Mark]) -> str:
    """``text`` without status lines and panels."""
    if not marks:
        return text
    parts, at = [], 0
    for mark in marks:
        parts.append(text[at : mark.start])
        at = mark.end
    parts.append(text[at:])
    return "\n\n".join(part.strip("\n") for part in parts if part.strip())


def panels(text: str, marks: Sequence[Mark]) -> Iterator[tuple[str, str]]:
    """Title and output of every panel."""
    for mark in marks:
        if mark.title is not None:
            output = text[mark.start : mark.end].removeprefix(mark.title).strip("\n")
            yield mark.title or "Tool output", output


def message_marks(message: Any) -> tuple[Mark, ...]:
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return ()
    return as_marks(
        (getattr(message, "additional_kwargs", None) or {}).get(MARKS_KEY), len(content)
    )


__all__ = [
    "MARKS_KEY",
    "Mark",
    "answer_of",
    "as_marks",
    "clean",
    "clip_marks",
    "message_marks",
    "panels",
    "render",
]
