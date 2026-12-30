"""Approval rules for an agent's own tools (Claude Agent and ACP agents).

Each driver classifies a tool call as an ``AgentAction``; ``agent_policy``
applies the CLI's approval settings (Manual / Auto / YOLO and the shell
toggles) to it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from copper_pilot_cli.copper_tools import (
    ApprovalMode,
    LocalToolBroker,
    dangerous_shell_command,
    outside_workspace_reason,
)

ActionKind = Literal["free", "read", "edit", "execute", "other"]


@dataclass(frozen=True, slots=True)
class AgentAction:
    """One agent tool call, classified for approval.

    ``target`` is the file path for ``read`` and ``edit`` and the command for
    ``execute``; ``free`` (web, todos, subagents) and ``other`` have none.
    """

    kind: ActionKind
    target: object = None


def agent_policy(
    broker: LocalToolBroker, workspace: Path, action: AgentAction
) -> tuple[Literal["allow", "ask"], str | None]:
    """("allow" | "ask", outside-the-workspace reason) under the CLI's approval settings."""
    yolo = broker.mode is ApprovalMode.YOLO
    outside_ok = yolo or (
        broker.mode is ApprovalMode.AUTO and broker.always_allow_dangerous_shell_commands
    )
    if action.kind == "free":
        return "allow", None
    if action.kind == "read":
        if action.target is None or inside_workspace(workspace, action.target):
            return "allow", None
        return ("allow" if outside_ok else "ask"), f"reads {action.target}"
    if action.kind == "execute":
        outside = outside_workspace_reason(action.target, workspace)
        if outside is not None:
            return ("allow" if outside_ok else "ask"), outside
        if yolo:
            return "allow", None
        if broker.mode is ApprovalMode.AUTO:
            danger = dangerous_shell_command(action.target)
            if (danger and broker.always_allow_dangerous_shell_commands) or (
                not danger and broker.always_allow_shell_commands
            ):
                return "allow", None
        return "ask", None
    if action.kind == "edit":
        if not inside_workspace(workspace, action.target):
            return ("allow" if outside_ok else "ask"), f"writes {action.target}"
        return ("allow" if broker.mode is not ApprovalMode.MANUAL else "ask"), None
    # Anything else (the user's own MCP tools, new built-ins): YOLO runs it.
    return ("allow" if yolo else "ask"), None


def inside_workspace(workspace: Path, raw: object) -> bool:
    if not isinstance(raw, str) or not raw:
        return False
    try:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = workspace / path
        path.resolve(strict=False).relative_to(workspace.resolve())
    except (OSError, ValueError, RuntimeError):
        return False
    return True
