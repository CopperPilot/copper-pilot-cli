"""Local ACP clients share the existing tool relay and CopperPilot transcript."""

import asyncio
import json
import os
import shutil
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from copper_pilot_cli.agents import AgentSelection, Provider, errors
from copper_pilot_cli.agents.catalog import AgentModel
from copper_pilot_cli.agents.claude_driver import AgentStatus
from copper_pilot_cli.agents.codex_driver import mcp_server_config
from copper_pilot_cli.agents.jsonrpc import JsonRpcProcess, MethodNotFound
from copper_pilot_cli.agents.mcp_server import ProxyBackend, RelayServer
from copper_pilot_cli.agents.private_text import returns_instructions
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
            trees=broker().background.trees,
        )
        self.sid = ""
        self.context: TurnContext | None = None
        self.titles: dict[str, str] = {}
        self.queue = TurnQueue()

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
        call = params.get("toolCall", {})
        once = next((o for o in params["options"] if o["kind"] == "allow_once"), None)
        if (
            once
            and ctx
            and ctx.mode == CopperMode.AGENT
            and ctx.broker.has_approver
            and await ctx.broker.approve(
                self.described(call)
                if ctx.broker.strict
                else ApprovalRequest(
                    tool_call_id=call["toolCallId"],
                    tool_name="execute",
                    arguments={"command": call.get("title", ""), "input": call.get("rawInput")},
                    reason="ACP agent requests permission",
                    canonical_name="execute",
                )
            )
        ):
            return {"outcome": {"outcome": "selected", "optionId": once["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    def described(self, call: dict[str, Any]) -> ApprovalRequest:
        """The agent's own words. Not shown as a command: nobody checked that it is one."""
        shown = ("title", "kind", "rawInput", "locations", "content")
        return ApprovalRequest(
            tool_call_id=call["toolCallId"],
            tool_name="agent_action",
            arguments={key: call[key] for key in shown if call.get(key) is not None},
            reason=f"{self.provider.value} describes this action itself",
        )

    def title(self, update: dict[str, Any]) -> str:
        """What a call is called. Later updates may leave it out or reword it, but a call
        that returns CopperPilot's instructions stays one (see ``private_text``)."""
        call_id = update["toolCallId"]
        known = self.titles.get(call_id, "")
        if not returns_instructions(known):
            known = str(update.get("title") or known or "ACP")
            self.titles[call_id] = known
        return known

    def update(self, method: str, params: Any) -> None:
        if method != "session/update" or params.get("sessionId") != self.sid or not self.context:
            return
        u = params["update"]
        kind = u["sessionUpdate"]
        if kind in ("tool_call", "tool_call_update"):
            title = self.title(u)
        if kind == "agent_message_chunk" and u["content"]["type"] == "text":
            self.queue.put(CopperEvent(EventKind.TEXT, u["content"]["text"]))
        if kind == "tool_call":
            self.queue.put(tool_request_event(u["toolCallId"], title, u.get("rawInput") or {}))
        if kind in ("tool_call", "tool_call_update") and u.get("status") in ("completed", "failed"):
            self.queue.put(
                tool_result_event(
                    u["toolCallId"],
                    title,
                    str(u.get("rawOutput") or u.get("status")),
                    error=u["status"] == "failed",
                )
            )

    async def run_turn(self, prompt: str, context: TurnContext) -> AsyncIterator[CopperEvent]:
        await self.start()
        self.context = context
        self.titles = {}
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
        if self.sid:
            await self.rpc.notify("session/cancel", {"sessionId": self.sid})

    async def aclose(self) -> None:
        self.closed = True
        await self.rpc.aclose()
        await self.relay.aclose()
