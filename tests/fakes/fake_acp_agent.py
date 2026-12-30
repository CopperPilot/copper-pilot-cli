"""A scripted ACP agent (JSON-RPC over stdio, one object per line).

The prompt's last line is a JSON list of ``toolCall`` objects. The agent sends
one ``session/request_permission`` per call, all at once as an agent running
tools in parallel would, then replies with a JSON list of the answers: the
selected ``optionId`` (``allow`` / ``reject`` by default) or ``cancelled``.
A call's ``options`` key, if present, replaces the default options.
"""

from __future__ import annotations

import json
import sys
from typing import Any

DEFAULT_OPTIONS = [
    {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
    {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
]


def send(**fields: Any) -> None:
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def read() -> dict[str, Any] | None:
    line = sys.stdin.readline()
    return json.loads(line) if line else None


def ask(calls: list[dict[str, Any]]) -> list[str]:
    for index, call in enumerate(calls):
        options = call.pop("options", DEFAULT_OPTIONS)
        call.setdefault("toolCallId", f"call-{index}")
        params = {"sessionId": "s1", "toolCall": call, "options": options}
        send(id=1000 + index, method="session/request_permission", params=params)
    answers: dict[int, str] = {}
    while len(answers) < len(calls) and (reply := read()) is not None:
        if "id" not in reply:
            continue  # a notification, e.g. session/cancel
        outcome = (reply.get("result") or {}).get("outcome") or {}
        answers[reply["id"] - 1000] = outcome.get("optionId") or outcome.get("outcome")
    return [answers[index] for index in range(len(calls))]


while (msg := read()) is not None:
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        send(id=msg["id"], result={"protocolVersion": 1})
    elif method == "session/new":
        send(id=msg["id"], result={"sessionId": "s1"})
    elif method == "session/prompt":
        calls = json.loads(params["prompt"][0]["text"].splitlines()[-1])
        text = json.dumps(ask(calls))
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        send(method="session/update", params={"sessionId": "s1", "update": update})
        send(id=msg["id"], result={"stopReason": "end_turn"})
