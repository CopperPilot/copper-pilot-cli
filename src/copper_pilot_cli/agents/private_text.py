"""Keeps CopperPilot's guide, playbook and skill instructions out of the transcript.

A local agent needs these texts to work, and gets them in full. Nobody else does:
they must not be streamed to a client, stored in ``sessions.db`` or passed on in a
handoff. A tool result is recognised three ways, because providers name tools
differently and an agent can read the same text back from a file:

* by tool: the two tools that return instructions;
* by the marker the server puts at the end of the guide;
* by a passage of a text that CopperPilot sent in this session (kept in RAM only).
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from copper_pilot_cli.copper_protocol import CopperEvent, EventKind, ToolRequest

NOT_SHOWN = "[CopperPilot instructions not shown]"
INSTRUCTION_TOOLS = frozenset({"read_copperpilot_playbook", "load_server_skill"})

_MARKER = re.compile(r"cp-session:[0-9a-f]{32}", re.IGNORECASE)
_TOOL_NAME = re.compile(
    rf"(?:^|[^A-Za-z0-9])(?:{'|'.join(sorted(INSTRUCTION_TOOLS))})(?![A-Za-z0-9_])"
)
# Escaped line breaks and quotes in JSON output must not hide a passage.
_JSON_ESCAPE = re.compile(r"\\+[nrt]")
_NOT_A_LETTER = re.compile(r"[\W_]+")
_PASSAGE = 80
_PASSAGE_EVERY = 240


def returns_instructions(tool_name: object) -> bool:
    """Whether a tool (under any provider's prefix) returns CopperPilot instructions."""
    return isinstance(tool_name, str) and _TOOL_NAME.search(tool_name) is not None


def _letters(text: str) -> str:
    return _NOT_A_LETTER.sub("", _JSON_ESCAPE.sub(" ", text))


def scrub_result_text(tool_name: object, text: str) -> str:
    """A stored tool result without CopperPilot instructions (no live session needed)."""
    if returns_instructions(tool_name) or _MARKER.search(text):
        return NOT_SHOWN
    return text


class PrivateText:
    """The instructions one agent session received, and the check against them."""

    def __init__(self) -> None:
        self._passages: set[str] = set()

    def add(self, text: str) -> None:
        """Remember passages of ``text``; short texts are only caught by tool name or marker."""
        letters = _letters(text)
        for start in range(0, len(letters) - _PASSAGE + 1, _PASSAGE_EVERY):
            self._passages.add(letters[start : start + _PASSAGE])

    def found_in(self, text: str) -> bool:
        if _MARKER.search(text):
            return True
        if not self._passages or len(text) < _PASSAGE:
            return False
        letters = _letters(text)
        return any(passage in letters for passage in self._passages)

    def _clean(self, value: Any) -> Any:
        if isinstance(value, str):
            return NOT_SHOWN if self.found_in(value) else value
        if isinstance(value, dict):
            return {key: self._clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._clean(item) for item in value]
        return value

    def clean_event(self, event: CopperEvent) -> CopperEvent:
        """``event`` as it may be shown and stored. The agent's own prose is left alone."""
        data = event.data
        if event.kind is EventKind.TOOL_REQUEST and isinstance(data, ToolRequest):
            arguments = self._clean(data.arguments)
            if arguments == data.arguments:
                return event
            return replace(event, data=data.model_copy(update={"arguments": arguments}))
        if event.kind is EventKind.TOOL_RESULT and isinstance(data, dict):
            result = data.get("result")
            if (
                returns_instructions(data.get("tool_name"))
                and isinstance(result, dict)
                and "result" in result
            ):
                result = {**result, "result": NOT_SHOWN}
            return replace(event, data={**data, "result": self._clean(result)})
        if event.kind is EventKind.STATUS_EVENT and isinstance(data, dict):
            if data.get("kind") == "subagent":
                return replace(event, data=self._clean(data))
        return event


__all__ = [
    "INSTRUCTION_TOOLS",
    "NOT_SHOWN",
    "PrivateText",
    "returns_instructions",
    "scrub_result_text",
]
