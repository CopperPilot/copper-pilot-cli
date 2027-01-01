"""Local ACP clients share the existing tool relay and CopperPilot transcript."""

import asyncio
import json
import os
import shlex
import shutil
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from copper_pilot_cli.agents import AgentSelection, Provider, errors
from copper_pilot_cli.agents.approval import (
    ActionKind,
    AgentAction,
    agent_policy,
    inside_workspace,
)
from copper_pilot_cli.agents.catalog import AgentModel
from copper_pilot_cli.agents.claude_driver import AgentStatus
from copper_pilot_cli.agents.codex_driver import mcp_server_config
from copper_pilot_cli.agents.jsonrpc import JsonRpcProcess, MethodNotFound
from copper_pilot_cli.agents.mcp_server import ProxyBackend, RelayServer
from copper_pilot_cli.agents.session import (
    AgentSession,
    TurnContext,
    TurnQueue,
    TurnUsage,
    final_event,
    tool_request_event,
    tool_result_event,
)
from copper_pilot_cli.agents.tool_proxy import ToolProxy
from copper_pilot_cli.copper_protocol import CopperEvent, CopperMode, EventKind
from copper_pilot_cli.copper_tools import ApprovalRequest, LocalToolBroker


def command(provider: Provider) -> list[str]:
    if provider == Provider.OPENCODE:
        return ["opencode", "acp"]
    if provider == Provider.ANTIGRAVITY:
        return ["agy", "acp", "--process-per-session"]
    try:
        args = json.loads(os.getenv("COPPER_PILOT_ACP_COMMAND", "[]"))
    except ValueError:
        return []
    return args if isinstance(args, list) and all(isinstance(a, str) for a in args) else []


def acp_status(provider: Provider) -> AgentStatus:
    args = command(provider)
    path = shutil.which(args[0]) if args else None
    return AgentStatus(
        bool(path),
        None,
        "installed" if path else "not installed" if args else "set COPPER_PILOT_ACP_COMMAND",
        path,
    )


class AcpRpc(JsonRpcProcess):
    async def _write(self, message: dict[str, Any]) -> None:
        await super()._write({"jsonrpc": "2.0", **message})

    async def open_session(self, cwd: Path, servers: list[dict[str, Any]]) -> dict[str, Any]:
        await self.start()
        await self.request(
            "initialize", {"protocolVersion": 1, "clientCapabilities": {}}, timeout=20
        )
        return await self.request(
            "session/new", {"cwd": str(cwd), "mcpServers": servers}, timeout=60
        )


def model_option(info: dict[str, Any]) -> dict[str, Any]:
    return next(
        (
            o
            for o in info.get("configOptions") or []
            if o.get("category") == "model" or o.get("id") == "model"
        ),
        {},
    )


async def acp_models(provider: Provider) -> list[AgentModel]:
    rpc = AcpRpc(command(provider))
    try:
        info = await rpc.open_session(Path.cwd(), [])
        option = model_option(info)
        rows = option.get("options") or (info.get("models") or {}).get("availableModels", [])
        return [
            AgentModel(id=row.get("value") or row["modelId"], label=row["name"])
            for group in rows
            for row in group.get("options", [group])
        ]
    except (RuntimeError, OSError, TimeoutError, KeyError):
        return []
    finally:
        await rpc.aclose()


# ACP tool kinds. fetch (web access) and think (the agent's own reasoning) change
# no files and are always allowed, like Claude's web tools. The rest (delete,
# move, switch_mode, other) are "other".
_ACP_KINDS: dict[str, ActionKind] = {
    "read": "read",
    "search": "read",
    "edit": "edit",
    "execute": "execute",
    "fetch": "free",
    "think": "free",
}


def acp_action(call: dict[str, Any], workspace: Path) -> AgentAction:
    """An ACP ``toolCall`` (kind, locations, rawInput), classified for ``agent_policy``.

    A read or search with no path at all searches the project, like Claude's Grep
    without a path. Any other request without a usable command or path, or with a
    malformed one, is "other", which Auto asks about.
    """
    kind = call.get("kind")
    kind = _ACP_KINDS.get(kind, "other") if isinstance(kind, str) else "other"
    raw = call.get("rawInput")
    raw = raw if isinstance(raw, dict) else {}
    if kind == "execute":
        command = raw.get("command")
        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            command = shlex.join(command)
        if not isinstance(command, str) or not command.strip():
            return AgentAction("other")
        return AgentAction("execute", command)
    if kind in ("read", "edit"):
        locations = call.get("locations")
        locations = [] if locations is None else locations
        if not isinstance(locations, list) or not isinstance(call.get("rawInput"), dict | None):
            return AgentAction("other")  # malformed: we cannot see its paths
        paths = [loc.get("path") if isinstance(loc, dict) else None for loc in locations]
        paths += [raw[key] for key in ("file_path", "filePath", "path") if raw.get(key) is not None]
        if not paths and kind == "read":
            return AgentAction("read")
        if not paths or not all(isinstance(path, str) and path for path in paths):
            return AgentAction("other")
        # Judge the request by its first path outside the workspace, if any.
        target = next((path for path in paths if not inside_workspace(workspace, path)), paths[0])
        return AgentAction(kind, target)
    return AgentAction(kind)


def approval_request(
    call: dict[str, Any], action: AgentAction, outside: str | None
) -> ApprovalRequest:
    """The prompt for a classified ACP request, shown like the CLI's own tools."""
    title = str(call.get("title") or "")
    raw = call.get("rawInput")
    raw = raw if isinstance(raw, dict) else {}
    if action.kind == "execute":
        name, arguments = "execute", {"command": action.target}
    elif action.kind == "edit":
        name, arguments = "edit_file", {**raw, "file_path": action.target}
    elif action.kind == "read":
        name, arguments = "read_file", {"file_path": action.target}
    else:
        name, arguments = title or str(call.get("kind") or "tool"), raw
    return ApprovalRequest(
        tool_call_id=str(call.get("toolCallId") or ""),
        tool_name=name,
        arguments=arguments,
        reason=f"Outside the workspace: {outside}" if outside else title or "ACP agent request",
        canonical_name=name,
        outside_workspace=outside,
    )


class AcpSession(AgentSession):
    def __init__(
        self,
        selection: AgentSelection,
        *,
        workspace: Path,
        proxy: ToolProxy,
        broker: Callable[[], LocalToolBroker],
    ) -> None:
        super().__init__(selection)
        self.provider = selection.provider
        self.workspace = workspace
        self.proxy = proxy
        self.relay = RelayServer(ProxyBackend(proxy))
        self.rpc = AcpRpc(
            command(self.provider),
            cwd=str(workspace),
            on_request=self.permission,
            on_notification=self.update,
        )
        self.sid = ""
        self.context: TurnContext | None = None
        self.queue = TurnQueue()
        # Agents can ask in parallel; the user sees one prompt at a time.
        self._permission_lock = asyncio.Lock()
        # Set by interrupt(): pending permission requests are answered "cancelled".
        self._cancelled = False

    @property
    def alive(self) -> bool:
        return not self.closed and self.rpc.running

    async def start(self) -> None:
        if self.sid:
            return
        if not acp_status(self.provider).installed:
            raise errors.not_installed(self.provider, self.provider.value)
        await self.proxy.start()
        config = mcp_server_config(await self.relay.start(), self.relay.token)
        server = {
            "name": "copperpilot",
            "command": config["command"],
            "args": config["args"],
            "env": [{"name": k, "value": v} for k, v in config["env"].items()],
        }
        try:
            info = await self.rpc.open_session(self.workspace, [server])
            self.sid = info["sessionId"]
            if self.selection.model:
                option = model_option(info)
                if option:
                    await self.rpc.request(
                        "session/set_config_option",
                        {
                            "sessionId": self.sid,
                            "configId": option["id"],
                            "value": self.selection.model,
                        },
                        timeout=30,
                    )
                else:
                    await self.rpc.request(
                        "session/set_model",
                        {"sessionId": self.sid, "modelId": self.selection.model},
                        timeout=30,
                    )
        except Exception as exc:
            await self.aclose()
            raise errors.classify_message(self.provider, str(exc)) from exc

    async def permission(self, method: str, params: Any) -> Any:
        if method != "session/request_permission":
            raise MethodNotFound
        ctx = self.context
        if ctx is None:
            # No turn running (it ended or was cancelled): ACP's answer is "cancelled".
            return {"outcome": {"outcome": "cancelled"}}
        call = params.get("toolCall") or {}

        def option(kind: str) -> str | None:
            return next((o["optionId"] for o in params["options"] if o["kind"] == kind), None)

        allow = option("allow_once")
        approved = bool(allow) and await self._approved(ctx, call)
        if self._cancelled or self.context is not ctx:
            # Interrupted while it waited: the turn is over, the action was not refused.
            return {"outcome": {"outcome": "cancelled"}}
        if approved:
            return {"outcome": {"outcome": "selected", "optionId": allow}}
        reject = option("reject_once") or option("reject_always")
        if reject:
            return {"outcome": {"outcome": "selected", "optionId": reject}}
        return {"outcome": {"outcome": "cancelled"}}

    async def _approved(self, ctx: TurnContext, call: dict[str, Any]) -> bool:
        action = acp_action(call, self.workspace)
        if ctx.mode is not CopperMode.AGENT and action.kind not in ("free", "read"):
            return False  # Ask and Plan mode: only reads, fetch and think.
        decision, outside = agent_policy(ctx.broker, self.workspace, action)
        if decision == "allow":
            return True
        if not ctx.broker.has_approver:
            return False
        async with self._permission_lock:
            if self._cancelled or self.context is not ctx:
                return False  # no prompt for a cancelled turn; permission() answers it
            return await ctx.broker.approve(approval_request(call, action, outside))

    def update(self, method: str, params: Any) -> None:
        if method != "session/update" or params.get("sessionId") != self.sid or not self.context:
            return
        u = params["update"]
        kind = u["sessionUpdate"]
        if kind == "agent_message_chunk" and u["content"]["type"] == "text":
            self.queue.put(CopperEvent(EventKind.TEXT, u["content"]["text"]))
        if kind == "tool_call":
            self.queue.put(
                tool_request_event(u["toolCallId"], u.get("title", "ACP"), u.get("rawInput") or {})
            )
        if kind in ("tool_call", "tool_call_update") and u.get("status") in ("completed", "failed"):
            self.queue.put(
                tool_result_event(
                    u["toolCallId"],
                    u.get("title", "ACP"),
                    str(u.get("rawOutput") or u.get("status")),
                    error=u["status"] == "failed",
                )
            )

    async def run_turn(self, prompt: str, context: TurnContext) -> AsyncIterator[CopperEvent]:
        await self.start()
        self.context = context
        self._cancelled = False
        self.queue = TurnQueue()
        self.proxy.emit = self.queue.put
        # ACP agents can persist prompts. Keep the private guide out of their history.
        prompt = (
            "For design tasks use CopperPilot MCP tools and read_copperpilot_playbook. "
            f"Current mode: {context.mode.value}.\n{prompt}"
        )
        task = asyncio.create_task(
            self.rpc.request(
                "session/prompt",
                {
                    "sessionId": self.sid,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            )
        )
        task.add_done_callback(lambda _: self.queue.end())
        try:
            async for event in self.queue.events():
                yield event
            result = await task
            if result.get("stopReason") != "end_turn":
                raise RuntimeError(result.get("stopReason"))
            usage = result.get("usage") or {}
            counts = TurnUsage(
                input_tokens=int(usage.get("inputTokens") or 0),
                output_tokens=int(usage.get("outputTokens") or 0),
            )
            if usage:
                await self.proxy.session.send_usage(
                    provider=self.provider.value,
                    model=self.selection.model,
                    input_tokens=counts.input_tokens,
                    output_tokens=counts.output_tokens,
                    cached_input_tokens=0,
                    turn_id=context.turn_id,
                )
            yield final_event(counts, model=self.selection.model)
        except RuntimeError as exc:
            raise errors.classify_message(self.provider, str(exc)) from exc
        finally:
            self.context = None
            self.proxy.emit = None
            if not task.done():
                task.cancel()
                await self.aclose()

    async def interrupt(self) -> None:
        self._cancelled = True
        if self.sid:
            await self.rpc.notify("session/cancel", {"sessionId": self.sid})

    async def aclose(self) -> None:
        self.closed = True
        await self.rpc.aclose()
        await self.relay.aclose()
