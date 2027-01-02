"""An in-memory ACP client for driving ``CopperAcpAgent`` without a process."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

from copper_pilot_cli.copper_auth import DeviceCredential

CREDENTIAL = DeviceCredential(
    api_key="cf_live_test", fingerprint="fingerprint", base_url="https://example.test"
)


def selected(option_id: str) -> RequestPermissionResponse:
    return RequestPermissionResponse(
        outcome=AllowedOutcome(outcome="selected", option_id=option_id)
    )


def cancelled() -> RequestPermissionResponse:
    return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))


class RecordingClient:
    """Records every request and update; ``answer`` decides the permissions."""

    def __init__(self, answer: Callable[[dict[str, Any]], Any] | str = "allow") -> None:
        self.answer = answer
        self.updates: list[Any] = []
        self.permissions: list[dict[str, Any]] = []

    async def session_update(self, session_id: str, update: Any, **_meta: Any) -> None:
        del session_id
        self.updates.append(update)

    async def request_permission(
        self, session_id: str, tool_call: Any, options: list[Any], **meta: Any
    ) -> RequestPermissionResponse:
        request = {
            "session_id": session_id,
            "tool_call": tool_call,
            "options": options,
            "permission": meta.get("copperpilot", {}).get("permission"),
        }
        self.permissions.append(request)
        reply = self.answer if isinstance(self.answer, str) else self.answer(request)
        if asyncio.iscoroutine(reply):
            reply = await reply
        return selected(reply) if isinstance(reply, str) else reply
