"""Structured progress for ACP clients that ask for it (``events`` in docs/acp.md).

ACP has no update for "the service is busy" or "a plan is ready". Without the opt-in the
CLI writes such lines into the chat as text. With it, each becomes one event in the
``_meta`` of a ``session_info_update``, and the chat holds only what the agent wrote.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml
from acp.schema import SessionInfoUpdate

from copper_pilot_cli.copper_features import parse_plan, plan_file
from copper_pilot_cli.copper_protocol import CAPACITY_WAITING_PHASES, PlanContext
from copper_pilot_cli.pinned_files import as_text, read_bytes

EVENTS_FEATURE = "events"
MAX_TITLE_CHARS = 500
MAX_COMMAND_CHARS = 2_000
MAX_PLAN_BYTES = 256 * 1024


class PlanRefused(Exception):
    """A plan that cannot be accepted, with the code a client sees."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def event_update(event: dict[str, Any]) -> SessionInfoUpdate:
    return SessionInfoUpdate(
        session_update="session_info_update", field_meta={"copperpilot": {"event": event}}
    )


def status(state: str, title: str, **known: Any) -> dict[str, Any]:
    """A status line; fields nobody knows are left out."""
    fields = {key: value for key, value in known.items() if value is not None}
    return {"type": "status", "state": state, "title": title[:MAX_TITLE_CHARS], **fields}


def answer_preview(text: str) -> dict[str, Any]:
    """The next piece of the answer while it is written; the message itself follows."""
    return {"type": "answer_preview", "text": text}


def capacity_status(title: str, data: dict[str, Any]) -> dict[str, Any]:
    """The hosted model waits for capacity, or stopped waiting."""
    if data.get("phase") not in CAPACITY_WAITING_PHASES:
        return status("recovered", title, model=data.get("model"))
    return status(
        "high_demand",
        title,
        model=data.get("model"),
        attempt=data.get("attempt"),
        retryInSeconds=data.get("retry_in_s"),
    )


def resume_status(title: str, data: dict[str, Any]) -> dict[str, Any]:
    """The CLI picks the turn up again, or stopped trying and left it resumable."""
    reason = data.get("reason")
    if not data.get("will_retry"):
        return status("paused", title, reason=reason)
    return status(
        "high_demand" if reason == "provider_busy" else "resuming",
        title,
        reason=reason,
        attempt=data.get("attempt"),
        retryInSeconds=data.get("delay_s"),
    )


def retry_status(title: str, data: dict[str, Any]) -> dict[str, Any]:
    return status(
        "reconnecting",
        title,
        attempt=data.get("attempt"),
        maxAttempts=data.get("max_attempts"),
        retryInSeconds=data.get("delay_s"),
        reason=data.get("error_type"),
    )


def background_event(processes: list[dict[str, Any]]) -> dict[str, Any]:
    """Every command that goes on in the background now, without its output."""
    return {
        "type": "background",
        "processes": [
            {
                "id": item.get("task_id"),
                "command": str(item.get("command") or "")[:MAX_COMMAND_CHARS],
                "description": str(item.get("description") or "")[:MAX_TITLE_CHARS],
                "pid": item.get("pid"),
                "status": item.get("status"),
                "exitCode": item.get("exit_code"),
                "durationSeconds": item.get("duration_s"),
            }
            for item in processes
        ],
    }


def handoff_event(marker: dict[str, Any]) -> dict[str, Any]:
    """The chat went to another agent, or to a new session of the same one."""
    keys = ("from", "to", "reason", "items", "omitted")
    return {"type": "handoff", **{key: marker.get(key) for key in keys}}


def read_plan(plan_id: str, workspace: Path) -> tuple[PlanContext, str]:
    """A plan file and the hash of exactly the text that was parsed.

    Raises:
        PlanRefused: There is no such plan, or it is too big to show whole.
    """
    try:
        path = plan_file(workspace / plan_id, workspace)
        raw = read_bytes(path)
        if len(raw) > MAX_PLAN_BYTES:
            raise PlanRefused("unknown_plan", "The plan is too big to show in full.")
        plan = parse_plan(path, workspace, text=as_text(raw))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise PlanRefused("unknown_plan", "There is no such plan in this project.") from exc
    return plan, hashlib.sha256(raw).hexdigest()


def plan_event(plan: PlanContext, digest: str) -> dict[str, Any]:
    return {
        "type": "plan",
        "planId": plan.file_path,
        "name": plan.name,
        "overview": plan.overview or "",
        "status": plan.overall_status,
        "sha256": digest,
        "todos": [todo.model_dump() for todo in plan.todos],
        "body": plan.body or "",
    }


def accepted_plan(wanted: Any, workspace: Path) -> PlanContext:
    """The plan a client accepted, if it is still the one the user read.

    Raises:
        PlanRefused: It is unknown, or its file changed since.
    """
    plan_id = wanted.get("planId") if isinstance(wanted, dict) else None
    digest = wanted.get("sha256") if isinstance(wanted, dict) else None
    if not isinstance(plan_id, str) or not isinstance(digest, str) or not plan_id:
        raise PlanRefused("unknown_plan", "acceptPlan needs the plan's planId and sha256.")
    plan, now = read_plan(plan_id, workspace)
    if now != digest:
        raise PlanRefused("plan_changed", "The plan changed since it was shown. Read it again.")
    return plan


__all__ = [
    "EVENTS_FEATURE",
    "PlanRefused",
    "accepted_plan",
    "background_event",
    "capacity_status",
    "event_update",
    "handoff_event",
    "plan_event",
    "read_plan",
    "resume_status",
    "retry_status",
    "status",
]
