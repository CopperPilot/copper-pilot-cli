"""Keeps CopperPilot's guide, playbook and skill instructions out of the transcript.

A local agent needs these texts to work, and gets them in full. Nobody else does:
they must not be streamed to a client, stored in ``sessions.db`` or passed on in a
handoff. A tool result is recognised three ways, because providers name tools
differently and an agent can read the same text back from a file:

* by tool: the two tools that return instructions;
* by the marker the server puts at the end of the guide;
* by a passage of a text that CopperPilot sent to this process (kept in RAM only);
  a short text by all of it, also inside a longer one when it is a phrase and not
  just a word.

A call stays what it was when later updates of it name no tool.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from typing import Any

from copper_pilot_cli.copper_protocol import CopperEvent, EventKind, ToolRequest

NOT_SHOWN = "[CopperPilot instructions not shown]"
INSTRUCTION_TOOLS = frozenset({"read_copperpilot_playbook", "load_server_skill"})

_MARKER = re.compile(r"cp-session:[0-9a-f]{32}", re.IGNORECASE)
_TOOL_NAME = re.compile(
    rf"(?:^|[^A-Za-z0-9])(?:{'|'.join(sorted(INSTRUCTION_TOOLS))})(?![A-Za-z0-9_])"
)
# Escaped line breaks, quotes and letters in JSON output must not hide a passage.
_JSON_ESCAPE = re.compile(r"\\+[nrt]")
_JSON_LETTERS = re.compile(r"(?:\\+u[0-9a-fA-F]{4})+")
# Letters and digits of every script count, not only Latin ones.
_NOT_A_LETTER = re.compile(r"[\W_]+")
_PASSAGE = 80
_PASSAGE_EVERY = 240
# From here on a text is recognised inside a longer one.
_SHORT = 24
# A shorter one too, if it is a phrase: "Keep U1 grounded" in a command gives the
# instruction away, while "decoupling" or "git diff" is in many ordinary commands.
_PHRASE, _PHRASE_WORDS = 12, 3
# Anything else must match as a whole.
# Below this nothing is recognised by its text ("OK" is not a secret).
_TINY = 8

# Kept for the process, not per chat: another chat can read the same text back.
_passages: set[str] = set()
_whole: set[str] = set()


def returns_instructions(tool_name: object) -> bool:
    """Whether a tool (under any provider's prefix) returns CopperPilot instructions."""
    return isinstance(tool_name, str) and _TOOL_NAME.search(tool_name) is not None


def _unescaped(match: re.Match[str]) -> str:
    units = re.findall(r"u([0-9a-fA-F]{4})", match[0])
    return bytes.fromhex("".join(units)).decode("utf-16-be", "replace")


def _letters(text: str) -> str:
    return _NOT_A_LETTER.sub("", _JSON_ESCAPE.sub(" ", _JSON_LETTERS.sub(_unescaped, text)))


def _is_phrase(text: str, letters: str) -> bool:
    if len(letters) < _PHRASE:
        return False
    # Letters without upper and lower case: most of these scripts do not separate words.
    if any(unicodedata.category(letter) == "Lo" for letter in letters):
        return True
    return len(_NOT_A_LETTER.sub(" ", _JSON_ESCAPE.sub(" ", text)).split()) >= _PHRASE_WORDS


def remember(text: str) -> None:
    """Recognise this text from now on, wherever it turns up."""
    letters = _letters(text)
    if len(letters) < _SHORT and not _is_phrase(text, letters):
        if len(letters) >= _TINY:
            _whole.add(letters)
        return
    last = max(len(letters) - _PASSAGE, 0)
    for start in [*range(0, last, _PASSAGE_EVERY), last]:
        _passages.add(letters[start : start + _PASSAGE])


def found_in(text: str) -> bool:
    """Whether ``text`` carries CopperPilot instructions."""
    if _MARKER.search(text):
        return True
    if not _passages and not _whole:
        return False
    letters = _letters(text)
    return letters in _whole or any(passage in letters for passage in _passages)


def scrub(value: Any) -> Any:
    """A copy of a tool's input or output with such texts replaced."""
    if isinstance(value, str):
        return NOT_SHOWN if found_in(value) else value
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    return value


def scrub_result_text(tool_name: object, text: str) -> str:
    """A stored tool result without CopperPilot instructions (no live session needed)."""
    return NOT_SHOWN if returns_instructions(tool_name) or found_in(text) else text


class PrivateText:
    """One agent session's events, as they may be shown and stored."""

    def __init__(self) -> None:
        self._calls: set[str] = set()

    def add(self, text: str) -> None:
        remember(text)

    def clean_event(self, event: CopperEvent) -> CopperEvent:
        """``event`` as it may be shown and stored. The agent's own prose is left alone."""
        data = event.data
        if event.kind is EventKind.TOOL_REQUEST and isinstance(data, ToolRequest):
            if returns_instructions(data.tool_name):
                self._calls.add(data.tool_call_id)
            arguments = scrub(data.arguments)
            if arguments == data.arguments:
                return event
            return replace(event, data=data.model_copy(update={"arguments": arguments}))
        if event.kind is EventKind.TOOL_RESULT and isinstance(data, dict):
            result = data.get("result")
            named = returns_instructions(data.get("tool_name"))
            if (
                (named or data.get("tool_call_id") in self._calls)
                and isinstance(result, dict)
                and "result" in result
            ):
                result = {**result, "result": NOT_SHOWN}
            return replace(event, data={**data, "result": scrub(result)})
        if event.kind is EventKind.STATUS_EVENT and isinstance(data, dict):
            if data.get("kind") == "subagent":
                return replace(event, data=scrub(data))
        return event


__all__ = [
    "INSTRUCTION_TOOLS",
    "NOT_SHOWN",
    "PrivateText",
    "found_in",
    "remember",
    "returns_instructions",
    "scrub",
    "scrub_result_text",
]
