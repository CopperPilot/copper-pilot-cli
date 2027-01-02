"""Project tools for Claude and Codex in the strict approval profile.

With ``copper-pilot acp --approval manual`` every write and command must reach the
client exactly as it will run. An agent's own tools cannot promise that: the user's
allow rules, hooks and MCP servers may run things without a question. So in this
profile the agent runs without its own file and shell tools and gets these instead.
They go through the chat's ``LocalToolBroker``, which asks, checks and runs them the
same way as CopperPilot's own actions.

``IsolatedTools`` is an MCP backend (``mcp_server.ToolBackend``): CopperPilot's tools
from the ``ToolProxy`` plus the project tools.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

from copper_pilot_cli.agents.session import clip
from copper_pilot_cli.agents.tool_proxy import ProgressFn, ToolOutcome, ToolProxy
from copper_pilot_cli.copper_protocol import CopperMode, ToolRequest
from copper_pilot_cli.copper_tools import LocalToolBroker

logger = logging.getLogger(__name__)

FIND_TOOL = "find_copperpilot_tools"
CALL_TOOL = "call_copperpilot_tool"
MAX_RESULT_CHARS = 100_000
_MAX_FOUND = 8

_TEXT = {"type": "string"}
_COUNT = {"type": "integer", "minimum": 1}
_PATH = {"type": "string", "description": "Relative to the project folder, or absolute inside it."}


def _spec(
    name: str,
    description: str,
    required: list[str],
    read_only: bool = False,
    /,
    **properties: Any,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
        "readOnly": read_only,
        "alwaysLoad": True,
    }


# Our name → the broker's tool.
LOCAL_TOOLS = {
    "workspace_read": "read_file",
    "workspace_list": "ls",
    "workspace_glob": "glob",
    "workspace_grep": "grep",
    "workspace_write": "write_file",
    "workspace_edit": "edit_file",
    "workspace_delete": "delete",
    "workspace_run": "execute",
}
_LOCAL_SPECS = [
    _spec(
        "workspace_read",
        "Read a text file of the project.",
        ["file_path"],
        True,
        file_path=_PATH,
        offset={**_COUNT, "description": "First line to read, from 1."},
        limit={**_COUNT, "description": "How many lines to read."},
    ),
    _spec("workspace_list", "List a folder of the project.", [], True, path=_PATH),
    _spec(
        "workspace_glob",
        "Find project files by name pattern, for example **/*.kicad_sch.",
        ["pattern"],
        True,
        pattern=_TEXT,
        path=_PATH,
    ),
    _spec(
        "workspace_grep",
        "Search the text of project files for a literal string.",
        ["pattern"],
        True,
        pattern=_TEXT,
        path=_PATH,
        glob={"type": "string", "description": "Only files matching this pattern."},
        output_mode={"type": "string", "enum": ["files_with_matches", "content", "count"]},
    ),
    _spec(
        "workspace_write",
        "Create a project file or replace its whole content. The user is asked first.",
        ["file_path", "content"],
        file_path=_PATH,
        content=_TEXT,
    ),
    _spec(
        "workspace_edit",
        "Replace exact text in a project file. The user is asked first.",
        ["file_path", "old_string", "new_string"],
        file_path=_PATH,
        old_string=_TEXT,
        new_string=_TEXT,
        replace_all={"type": "boolean"},
    ),
    _spec(
        "workspace_delete",
        "Delete a project file or folder. The user is asked first.",
        ["file_path"],
        file_path=_PATH,
    ),
    _spec(
        "workspace_run",
        "Run a shell command in the project folder. The user sees the whole command and is "
        "asked first, so prefer the read and search tools where they are enough.",
        ["command"],
        command=_TEXT,
        description={"type": "string", "description": "What it does, in a few words."},
        timeout={**_COUNT, "description": "Seconds to wait before it goes on in the background."},
    ),
]
_FINDER_SPECS = [
    _spec(
        FIND_TOOL,
        "Find more CopperPilot tools (layout, libraries, fabrication, simulation, parts and so "
        "on) by words. Returns their names, descriptions and arguments.",
        ["query"],
        True,
        query=_TEXT,
    ),
    _spec(
        CALL_TOOL,
        f"Call a CopperPilot tool that {FIND_TOOL} returned.",
        ["name", "arguments"],
        name=_TEXT,
        arguments={"type": "object", "additionalProperties": True},
    ),
]
ISOLATED_NOTE = (
    "You work on an electronics project inside CopperPilot. Your own file, shell, web-page and "
    "subagent tools are switched off here. Use the workspace_* tools for the project's files and "
    "for commands, and the CopperPilot tools for the design. The user approves each write and "
    "command: when one is refused, do not look for another way to do the same thing; say what "
    "you wanted to do and why."
)
_MODE_NOTES = {
    CopperMode.ASK: "[Ask mode: answer only. Nothing can be written or run.]",
    CopperMode.PLAN: "[Plan mode: write no files. Your final message is the plan the user will "
    "accept or reject, so make it complete.]",
}


def with_mode_note(prompt: str, mode: CopperMode) -> str:
    note = _MODE_NOTES.get(mode)
    return f"{note}\n\n{prompt}" if note else prompt


def shown_call(name: str, arguments: Any) -> tuple[str, dict[str, Any]]:
    """A call as chat transcripts and clients know it: the broker's or the hosted tool's name."""
    arguments = arguments if isinstance(arguments, dict) else {}
    if name == CALL_TOOL:
        inner = arguments.get("arguments")
        return str(arguments.get("name") or CALL_TOOL), inner if isinstance(inner, dict) else {}
    return LOCAL_TOOLS.get(name, name), arguments


class IsolatedTools:
    """CopperPilot's tools plus the project tools, for an agent without tools of its own."""

    # Approvals carry the agent's own tool call id, like its tool call updates.
    uses_call_ids = True

    def __init__(
        self, proxy: ToolProxy, broker: Callable[[], LocalToolBroker], *, finder: bool = False
    ) -> None:
        self.proxy = proxy
        self._broker = broker
        # For an agent that cannot load tools on demand: only the core CopperPilot tools are
        # listed, and two more tools find and call the rest (about 150 tools, 50K tokens).
        self.finder = finder
        self._jobs: set[asyncio.Future[Any]] = set()

    async def stop(self) -> None:
        """Withdraw everything still waiting or running: its turn is over."""
        jobs = list(self._jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def read_guide(self) -> str:
        await self.proxy.start()
        return self.proxy.guide

    async def list_tools(self) -> list[dict[str, Any]]:
        hosted = await self.proxy.list_tools()
        if self.finder:
            hosted = [item for item in hosted if item.get("alwaysLoad")] + _FINDER_SPECS
        return [*_LOCAL_SPECS, *(item for item in hosted if item["name"] not in LOCAL_TOOLS)]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        progress: ProgressFn | None = None,
        call_id: str | None = None,
    ) -> ToolOutcome:
        if name in LOCAL_TOOLS:
            return await self._run_local(name, arguments, call_id or f"local-{uuid.uuid4().hex}")
        if name == FIND_TOOL and self.finder:
            return await self._find(str(arguments.get("query") or ""))
        if name == CALL_TOOL and self.finder:
            name, arguments = shown_call(name, arguments)
            if name == CALL_TOOL or name in LOCAL_TOOLS:
                return ToolOutcome.text(
                    f"{CALL_TOOL} needs a tool from {FIND_TOOL}.", is_error=True
                )
        return await self.proxy.call_tool(name, arguments, progress=progress, call_id=call_id)

    def _refusal(self, name: str) -> str | None:
        mode = self.proxy.mode
        if mode is CopperMode.AGENT:
            return None
        writes = name in {"workspace_write", "workspace_edit", "workspace_delete"}
        if writes or (name == "workspace_run" and mode is CopperMode.ASK):
            return (
                f"This chat is in {mode.value.title()} mode, so {name} is off. Ask the user "
                "to switch to Agent mode."
            )
        return None

    async def _run_local(self, name: str, arguments: dict[str, Any], call_id: str) -> ToolOutcome:
        refused = self._refusal(name)
        if refused is not None:
            return ToolOutcome.text(refused, is_error=True)
        spec = next(item for item in _LOCAL_SPECS if item["name"] == name)
        known = spec["inputSchema"]["properties"]
        unknown = sorted(set(arguments) - set(known))
        if unknown:
            return ToolOutcome.text(f"{name} has no argument {unknown[0]!r}.", is_error=True)
        broker = self._broker()
        if not broker.strict:
            # Never reached by the drivers; these tools promise a question per action.
            return ToolOutcome.text(
                "Project tools need the strict approval profile.", is_error=True
            )
        request = ToolRequest(
            tool_call_id=call_id, tool_name=LOCAL_TOOLS[name], arguments=dict(arguments)
        )
        # Every call arrives once: a repeated id is another call, not a repeated one.
        job = asyncio.ensure_future(broker.execute(request, replay=False))
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        try:
            await asyncio.wait({job})
            if job.cancelled():
                return ToolOutcome.text("Stopped.", is_error=True)
            result = job.result()
        except asyncio.CancelledError:
            job.cancel()
            raise
        except Exception as exc:  # noqa: BLE001 - refusals and bad arguments go to the agent
            logger.info("%s failed (%s)", name, type(exc).__name__)
            return ToolOutcome.text(str(exc) or type(exc).__name__, is_error=True)
        return local_outcome(result)

    async def _find(self, query: str) -> ToolOutcome:
        words = [word for word in query.lower().replace("_", " ").split() if len(word) > 1]
        ranked = []
        for item in await self.proxy.list_tools():
            name = item["name"].lower().replace("_", " ")
            text = str(item.get("description") or "").lower()
            score = sum(4 * (word in name) + (word in text) for word in words)
            if score and not item.get("alwaysLoad"):
                ranked.append((-score, item["name"], item))
        found = [
            {key: item[key] for key in ("name", "description", "inputSchema")}
            for _score, _name, item in sorted(ranked, key=lambda entry: entry[:2])[:_MAX_FOUND]
        ]
        if not found:
            return ToolOutcome.text("No CopperPilot tool matches. Try other words.")
        return ToolOutcome.text(json.dumps(found, ensure_ascii=False))


def local_outcome(result: Any) -> ToolOutcome:
    """A broker result as the agent reads it."""
    if not isinstance(result, dict):
        return ToolOutcome.text(clip(str(result), MAX_RESULT_CHARS))
    if result.get("error"):
        return ToolOutcome.text(clip(str(result["error"]), MAX_RESULT_CHARS), is_error=True)
    body = result.get("result")
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
    text = clip(text, MAX_RESULT_CHARS)
    if isinstance(result.get("exit_code"), int):
        text = f"{text}\n[exit code {result['exit_code']}]"
    return ToolOutcome.text(text or "(no output)")


__all__ = [
    "CALL_TOOL",
    "FIND_TOOL",
    "ISOLATED_NOTE",
    "LOCAL_TOOLS",
    "IsolatedTools",
    "local_outcome",
    "shown_call",
    "with_mode_note",
]
