"""Codex: the user's own ``codex app-server`` over stdio JSON-RPC (no extra dependency).

``initialize {clientInfo: {name: "CopperPilot CLI"}}`` → ``thread/start
{ephemeral: true, cwd, developerInstructions: <guide>, config: {mcp_servers:
{copperpilot: ...}, features: {multi_agent: true}}}`` → ``turn/start`` per
turn. Item notifications become CopperPilot events; approvals, user input
and MCP elicitations go to the TUI. Codex's own login (``codex login``, or
``OPENAI_API_KEY``) is used as is: we never read ``auth.json``.

In the strict approval profile (``LocalToolBroker.strict``) the thread is isolated:
Codex has no tools, rules, hooks, MCP servers or AGENTS.md of its own, and calls ours
through ``item/tool/call``; see ``isolated.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from copper_pilot_cli._version import __version__
from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.agents import errors as agent_errors
from copper_pilot_cli.agents.catalog import AgentModel, codex_models
from copper_pilot_cli.agents.claude_driver import AgentStatus, _run
from copper_pilot_cli.agents.isolated import (
    ISOLATED_NOTE,
    IsolatedTools,
    shown_call,
    with_mode_note,
)
from copper_pilot_cli.agents.jsonrpc import (
    JsonRpcError,
    JsonRpcProcess,
    MethodNotFound,
    ProcessExited,
)
from copper_pilot_cli.agents.mcp_server import RELAY_TOKEN_ENV, ProxyBackend, RelayServer
from copper_pilot_cli.agents.session import (
    AgentSession,
    TurnContext,
    TurnQueue,
    TurnUsage,
    context_event,
    final_event,
    plan_event,
    subagent_event,
    todo_event,
    tool_request_event,
    tool_result_event,
)
from copper_pilot_cli.agents.tool_proxy import SUBAGENT_TOOL, ToolOutcome, ToolProxy
from copper_pilot_cli.copper_config import API_URL_ENV, APP_HOME_ENV
from copper_pilot_cli.copper_protocol import CopperEvent, CopperMode, EventKind
from copper_pilot_cli.copper_tools import (
    ApprovalMode,
    ApprovalRequest,
    LocalToolBroker,
    routine_action,
)

logger = logging.getLogger(__name__)

CODEX_BINARY = "codex"
CLIENT_NAME = "CopperPilot CLI"
MCP_SERVER_NAME = "copperpilot"
TOOL_TIMEOUT_SECONDS = 900
_STATUS_TIMEOUT = 20.0
# The first version whose isolated threads we have verified. Older ones ignore the
# option and would run with all of their own tools.
MIN_ISOLATED_VERSION = (0, 180, 0)
_ISOLATED_TURN = {
    "approvalPolicy": "untrusted",
    "approvalsReviewer": "user",
    "environments": [],
}
# Where an isolated thread sends the chat and CopperPilot's guide: OpenAI, with the
# user's own login, whatever provider or address ``config.toml`` names. The empty
# address is Codex's built-in one, which depends on the kind of login.
OPENAI_PROVIDER = "openai"
ISOLATED_CONFIG = {
    "model_provider": OPENAI_PROVIDER,
    "openai_base_url": "",
    "chatgpt_base_url": "https://chatgpt.com/backend-api/",
}
# Work of Codex's own tools: an isolated thread has none of it.
_OWN_ACTIONS = frozenset(
    {"commandExecution", "fileChange", "mcpToolCall", "imageView", "collabAgentToolCall"}
)
_PLAN_LABELS = {
    "plus": "ChatGPT Plus",
    "pro": "ChatGPT Pro",
    "prolite": "ChatGPT Pro Lite",
    "promax": "ChatGPT Pro Max",
    "team": "ChatGPT Team",
    "business": "ChatGPT Business",
    "enterprise": "ChatGPT Enterprise",
    "edu": "ChatGPT Edu",
    "free": "ChatGPT Free",
    "go": "ChatGPT Go",
}


def find_codex() -> str | None:
    return shutil.which(CODEX_BINARY)


def client_info() -> dict[str, Any]:
    return {"name": CLIENT_NAME, "title": CLIENT_NAME, "version": __version__}


def app_server_argv(codex: str, *, isolated: bool = False) -> list[str]:
    argv = [codex, "app-server", "-c", "thread_unload_delay_secs=0"]
    if isolated:
        for name, value in ISOLATED_CONFIG.items():
            argv += ["-c", f"{name}={json.dumps(value)}"]
        # A program of the user's that gets every prompt and answer.
        argv += ["-c", "notify=[]"]
    return argv


def mcp_server_config(relay_address: str, relay_token: str) -> dict[str, Any]:
    """``mcp_servers.copperpilot``: this CLI's ``mcp --tools-session``, relayed to us."""
    env = {RELAY_TOKEN_ENV: relay_token}
    for name in (APP_HOME_ENV, API_URL_ENV):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return {
        "command": sys.executable,
        "args": ["-m", "copper_pilot_cli", "mcp", "--tools-session", "--relay", relay_address],
        "env": env,
        "tool_timeout_sec": TOOL_TIMEOUT_SECONDS,
        "startup_timeout_sec": 60,
    }


def turn_policy(approval: ApprovalMode, mode: CopperMode) -> dict[str, Any]:
    """``approvalPolicy`` and ``sandboxPolicy`` for one turn (T3's runtime-mode table)."""
    if mode is not CopperMode.AGENT:
        return {"approvalPolicy": "on-request", "sandboxPolicy": {"type": "readOnly"}}
    if approval is ApprovalMode.YOLO:
        return {
            "approvalPolicy": {
                "granular": {
                    "mcp_elicitations": True,
                    "request_permissions": False,
                    "rules": False,
                    "sandbox_approval": False,
                    "skill_approval": False,
                }
            },
            "sandboxPolicy": {"type": "dangerFullAccess"},
        }
    if approval is ApprovalMode.AUTO:
        return {"approvalPolicy": "on-request", "sandboxPolicy": {"type": "workspaceWrite"}}
    return {"approvalPolicy": "untrusted", "sandboxPolicy": {"type": "readOnly"}}


def _version(text: str | None, before: str = "") -> tuple[int, ...] | None:
    found = re.search(before + r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in found.groups()) if found else None


def codex_version(initialized: Any) -> tuple[int, ...] | None:
    """``(0, 180, 0)`` from the ``userAgent`` of the ``initialize`` answer."""
    agent = initialized.get("userAgent") if isinstance(initialized, dict) else None
    return _version(agent, "/") if isinstance(agent, str) else None


def can_isolate(version: str | None) -> bool:
    """Whether this Codex can run without its own tools (the strict profile)."""
    return (_version(version) or (0,)) >= MIN_ISOLATED_VERSION


_NO_LOGIN = "not logged in: run `codex login` (or set OPENAI_API_KEY)"


def account_label(payload: Any, *, openai: bool = False) -> tuple[bool | None, str]:
    """(logged_in, label) from ``account/read``.

    ``openai``: only a named ChatGPT or API key login counts. Codex needs none for a model
    provider of the user's own, and says so in the same answer.
    """
    if not isinstance(payload, dict):
        return None, "login status unknown"
    account = payload.get("account")
    kind = account.get("type") if isinstance(account, dict) else None
    if openai and kind not in {"chatgpt", "apiKey"}:
        return False, _NO_LOGIN
    if isinstance(account, dict):
        if kind == "chatgpt":
            plan = str(account.get("planType") or "")
            return True, f"Authenticated · {_PLAN_LABELS.get(plan, 'ChatGPT ' + plan).strip()}"
        if kind == "apiKey":
            return True, "Authenticated · API key"
        return True, f"Authenticated · {kind}"
    if payload.get("requiresOpenaiAuth") is True:
        return False, _NO_LOGIN
    return True, "Authenticated"


async def _probe(method: str, params: dict[str, Any], *, isolated: bool = False) -> Any:
    codex = find_codex()
    if codex is None:
        return None
    rpc = JsonRpcProcess(app_server_argv(codex, isolated=isolated))
    await rpc.start()
    try:
        await rpc.request(
            "initialize",
            {"clientInfo": client_info(), "capabilities": {"experimentalApi": True}},
            timeout=_STATUS_TIMEOUT,
        )
        await rpc.notify("initialized")
        return await rpc.request(method, params, timeout=_STATUS_TIMEOUT)
    finally:
        await rpc.aclose()


async def codex_status(*, isolated: bool = False) -> AgentStatus:
    """``isolated``: as the strict profile would use it, with the OpenAI login only."""
    path = find_codex()
    if path is None:
        return AgentStatus(False, None, "not installed (`codex` not on PATH)")
    _code, printed = await _run([path, "--version"])
    numbers = _version(printed)
    version = ".".join(map(str, numbers)) if numbers else None
    try:
        payload = await _probe("account/read", {"refreshToken": False}, isolated=isolated)
    except (JsonRpcError, ProcessExited, TimeoutError, OSError) as exc:
        return AgentStatus(
            True, None, f"installed; status unavailable ({type(exc).__name__})", path, version
        )
    logged_in, label = account_label(payload, openai=isolated)
    return AgentStatus(True, logged_in, label, path, version, "" if logged_in else "auth")


async def list_codex_models(*, isolated: bool = False) -> list[AgentModel]:
    """Models from the user's own Codex (``model/list``)."""
    try:
        payload = await _probe("model/list", {"includeHidden": False}, isolated=isolated)
    except (JsonRpcError, ProcessExited, TimeoutError, OSError) as exc:
        logger.info("codex model/list failed (%s)", type(exc).__name__)
        return []
    return codex_models(payload)


def _not_isolated(why: str) -> agent_errors.AgentError:
    return agent_errors.AgentError(
        agent_errors.PROTOCOL,
        f"Codex cannot be limited the way asking before every action needs: {why}.",
        provider=Provider.CODEX,
        retryable=False,
    )


def _error_info_kind(info: Any) -> str | None:
    if isinstance(info, str):
        return info
    if isinstance(info, dict) and info:
        return next(iter(info))
    return None


class CodexSession(AgentSession):
    """One ``codex app-server`` process with one ephemeral thread."""

    provider = Provider.CODEX

    def __init__(
        self,
        selection: AgentSelection,
        *,
        workspace: Path,
        proxy: ToolProxy,
        broker: Callable[[], LocalToolBroker],
        codex_path: str | None = None,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        super().__init__(selection)
        self.workspace = workspace
        self.proxy = proxy
        self._broker = broker
        self.codex_path = codex_path
        self.argv = argv
        self.env = env
        self.relay = RelayServer(ProxyBackend(proxy))
        self.isolated = IsolatedTools(proxy, broker, finder=True) if broker().strict else None
        self._broken = False
        self.rpc: JsonRpcProcess | None = None
        self.thread_id: str | None = None
        self.model: str | None = selection.model
        self.window: int | None = None
        self._turn: TurnQueue | None = None
        self._turn_id: str | None = None
        self._translator: _Translator | None = None
        self._mode = CopperMode.AGENT
        self._file_changes: dict[str, list[str]] = {}
        self._rate_limits: dict[str, Any] = {}
        self._prompt_lock = asyncio.Lock()
        self._exit_watch: asyncio.Task[None] | None = None

    @property
    def context_window(self) -> int | None:
        return self.window

    @property
    def alive(self) -> bool:
        return not self.closed and not self._broken and (self.rpc is None or self.rpc.running)

    async def start(self) -> None:
        if self.rpc is not None:
            return
        argv = self.argv
        if argv is None:
            codex = self.codex_path or find_codex()
            if codex is None:
                raise agent_errors.not_installed(Provider.CODEX, CODEX_BINARY)
            argv = app_server_argv(codex, isolated=self.isolated is not None)
        await self.proxy.start()
        address = await self.relay.start() if self.isolated is None else ""
        self.rpc = JsonRpcProcess(
            argv,
            on_request=self._on_request,
            on_notification=self._on_notification,
            env=self.env,
            cwd=str(self.workspace),
            trees=self._broker().background.trees,
        )
        try:
            await self.rpc.start()
        except OSError as exc:
            raise agent_errors.not_installed(Provider.CODEX, argv[0]) from exc
        try:
            initialized = await self.rpc.request(
                "initialize",
                {"clientInfo": client_info(), "capabilities": {"experimentalApi": True}},
                timeout=60,
            )
            await self.rpc.notify("initialized")
            params: dict[str, Any] = {
                "ephemeral": True,
                "cwd": str(self.workspace),
                # The guide: RAM only, never logged or stored.
                "developerInstructions": self.proxy.guide or None,
            }
            if self.isolated is not None:
                params |= await self._isolated_thread(self.isolated, initialized)
            else:
                params["config"] = {
                    "mcp_servers": {MCP_SERVER_NAME: mcp_server_config(address, self.relay.token)},
                    "features": {"multi_agent": True},
                }
                params |= turn_policy(self._broker().mode, CopperMode.AGENT)
                params["sandbox"] = {
                    "readOnly": "read-only",
                    "workspaceWrite": "workspace-write",
                    "dangerFullAccess": "danger-full-access",
                }[params.pop("sandboxPolicy")["type"]]
            if self.selection.model:
                params["model"] = self.selection.model
            response = await self.rpc.request("thread/start", params, timeout=120)
            if self.isolated is not None and (
                not isinstance(response, dict) or response.get("modelProvider") != OPENAI_PROVIDER
            ):
                raise _not_isolated("it started with another model provider")
        except agent_errors.AgentError:
            await self.aclose()
            raise
        except JsonRpcError as exc:
            await self.aclose()
            raise self._classify(str(exc), exc.data) from exc
        except (ProcessExited, TimeoutError) as exc:
            await self.aclose()
            detail = self.rpc.stderr_tail if self.rpc is not None else ""
            raise agent_errors.process_exited(
                Provider.CODEX, getattr(exc, "returncode", None), detail
            ) from exc
        thread = response.get("thread") if isinstance(response, dict) else None
        self.thread_id = str((thread or {}).get("id") or "")
        if isinstance(response, dict) and isinstance(response.get("model"), str):
            self.model = response["model"]
        if not self.thread_id:
            await self.aclose()
            raise agent_errors.AgentError(
                agent_errors.PROTOCOL, "Codex did not start a thread.", provider=Provider.CODEX
            )

    async def _isolated_thread(self, tools: IsolatedTools, initialized: Any) -> dict[str, Any]:
        """``thread/start`` options of a thread whose only tools are ours."""
        version = codex_version(initialized)
        if version is None or version < MIN_ISOLATED_VERSION:
            found = ".".join(map(str, version)) if version else "an unknown version"
            raise agent_errors.AgentError(
                agent_errors.PROTOCOL,
                f"Asking before every action needs Codex "
                f"{'.'.join(map(str, MIN_ISOLATED_VERSION))} or newer, and this is {found}. "
                "Update Codex, then try again.",
                provider=Provider.CODEX,
                retryable=False,
            )
        return {
            **_ISOLATED_TURN,
            **await self._isolated_provider(),
            "sandbox": "read-only",
            "isolatedDynamicTools": True,
            "baseInstructions": f"You are Codex, a careful engineering agent. {ISOLATED_NOTE}",
            "dynamicTools": [
                {
                    "type": "function",
                    "name": item["name"],
                    "description": item["description"],
                    "inputSchema": item["inputSchema"],
                }
                for item in await tools.list_tools()
            ],
        }

    async def _isolated_provider(self) -> dict[str, Any]:
        """Check that the chat goes to OpenAI with the user's login, and to a model it has."""
        assert self.rpc is not None
        cwd = {"cwd": str(self.workspace)}
        answer = await self.rpc.request("config/read", cwd, timeout=60)
        config = answer.get("config") if isinstance(answer, dict) else None
        if not isinstance(config, dict):
            raise _not_isolated("it did not show its configuration")
        for name, wanted in ISOLATED_CONFIG.items():
            # Managed settings of a company can win over ours.
            if (config.get(name) or "") != wanted:
                raise _not_isolated(f"its configuration sets {name}")
        account = await self.rpc.request("account/read", {"refreshToken": False}, timeout=60)
        if account_label(account, openai=True)[0] is not True:
            raise agent_errors.AgentError(
                agent_errors.AUTH_REQUIRED,
                "Asking before every action needs Codex's own OpenAI login; a model provider "
                "from config.toml is not used then. Run `codex login` in a terminal, then send "
                "your message again.",
                provider=Provider.CODEX,
                retryable=False,
            )
        params = {"modelProvider": OPENAI_PROVIDER}
        if not self.selection.model:
            listed = await self.rpc.request("model/list", {"includeHidden": True}, timeout=60)
            models = codex_models(listed)
            default = next((item.id for item in models if item.is_default), None)
            # ``config.toml`` may name a model of the provider that is not used here.
            if default and config.get("model") not in {item.id for item in models}:
                params["model"] = default
        return params

    def _classify(self, message: str, data: Any = None) -> agent_errors.AgentError:
        lowered = message.lower()
        if "login" in lowered or "auth" in lowered or "unauthorized" in lowered:
            return agent_errors.auth_required(Provider.CODEX, message)
        del data
        return agent_errors.classify_message(Provider.CODEX, message)

    # ---------------------------------------------------------------- turns

    async def run_turn(self, prompt: str, context: TurnContext) -> AsyncIterator[CopperEvent]:
        await self.start()
        assert self.rpc is not None and self.thread_id
        if not self.rpc.running:
            raise agent_errors.process_exited(Provider.CODEX, None, self.rpc.stderr_tail)
        self._mode = context.mode
        turn = TurnQueue()
        translator = _Translator(self)
        self._turn, self._translator = turn, translator
        self.proxy.emit = turn.put
        params: dict[str, Any] = {
            "threadId": self.thread_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
        }
        if self.isolated is not None:
            params["input"][0]["text"] = with_mode_note(prompt, context.mode)
            params |= {**_ISOLATED_TURN, "sandboxPolicy": {"type": "readOnly"}}
        else:
            params |= turn_policy(context.broker.mode, context.mode)
        if self.selection.model:
            params["model"] = self.selection.model
        if self.selection.effort:
            params["effort"] = self.selection.effort
        watch = asyncio.create_task(self._watch_exit(turn))
        finished = False
        try:
            try:
                response = await self.rpc.request("turn/start", params, timeout=120)
            except JsonRpcError as exc:
                raise self._classify(str(exc), exc.data) from exc
            except ProcessExited as exc:
                raise agent_errors.process_exited(
                    Provider.CODEX, exc.returncode, exc.stderr_tail
                ) from exc
            identifier = ((response or {}).get("turn") or {}).get("id")
            self._turn_id = str(identifier) if identifier else None
            translator.started(self._turn_id)
            async for event in turn.events():
                yield event
            finished = True
        finally:
            watch.cancel()
            self.proxy.emit = None
            self._turn = None
            if self.isolated is not None:
                await self.isolated.stop()
            if not finished:
                await self.interrupt()
        if translator.failure is not None:
            raise translator.failure
        usage = translator.usage
        await self.proxy.session.send_usage(
            provider=self.provider.value,
            model=self.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            turn_id=context.turn_id,
        )
        event = context_event(usage)
        if event is not None:
            yield event
        yield final_event(usage, model=self.model)

    async def _watch_exit(self, turn: TurnQueue) -> None:
        assert self.rpc is not None and self.rpc.exited is not None
        code = await asyncio.shield(self.rpc.exited)
        turn.fail(agent_errors.process_exited(Provider.CODEX, code, self.rpc.stderr_tail))

    async def compact(self) -> str:
        """Codex's own compaction (``thread/compact/start``)."""
        if self.rpc is None or not self.rpc.running or not self.thread_id:
            return "There is no live Codex session to compact."
        try:
            await self.rpc.request(
                "thread/compact/start", {"threadId": self.thread_id}, timeout=600
            )
        except (JsonRpcError, ProcessExited, TimeoutError) as exc:
            return f"Compaction failed: {exc}"
        return "Codex compacted its context."

    async def interrupt(self) -> None:
        if self._broken:
            return  # its owner kills the process right away
        if self.rpc is None or not self.rpc.running or not self.thread_id or not self._turn_id:
            return
        with contextlib.suppress(Exception):
            await self.rpc.request(
                "turn/interrupt", {"threadId": self.thread_id, "turnId": self._turn_id}, timeout=5
            )

    async def aclose(self) -> None:
        self.closed = True
        if self.rpc is not None:
            await self.rpc.aclose()
        await self.relay.aclose()

    # -------------------------------------------------------- notifications

    def _on_notification(self, method: str, params: Any) -> None:
        if not isinstance(params, dict):
            return
        if method == "account/rateLimits/updated":
            limits = params.get("rateLimits")
            self._rate_limits = limits if isinstance(limits, dict) else {}
            return
        if method == "thread/tokenUsage/updated" and isinstance(params.get("tokenUsage"), dict):
            window = params["tokenUsage"].get("modelContextWindow")
            if isinstance(window, int) and window > 0:
                self.window = window
        translator, turn = self._translator, self._turn
        if translator is None or turn is None:
            return
        if params.get("threadId") not in {None, self.thread_id}:
            return
        kind = (params.get("item") or {}).get("type") if method == "item/started" else None
        if self.isolated is not None and kind in _OWN_ACTIONS:
            self._broken = True
            turn.fail(
                agent_errors.AgentError(
                    agent_errors.PROTOCOL,
                    f"Codex used a tool of its own ({kind}) although they are switched off, so "
                    "the turn was stopped. Update Codex and CopperPilot, then try again.",
                    provider=Provider.CODEX,
                    retryable=False,
                )
            )
            return
        for event in translator.feed(method, params):
            turn.put(event)
        if translator.done:
            turn.end()

    def usage_limit_reset(self) -> str | None:
        windows = [self._rate_limits.get("primary"), self._rate_limits.get("secondary")]
        resets = [
            item.get("resetsAt")
            for item in windows
            if isinstance(item, dict) and (item.get("usedPercent") or 0) >= 100
        ]
        resets = [value for value in resets if isinstance(value, int)]
        return agent_errors.epoch_to_iso(max(resets)) if resets else None

    # ------------------------------------------------------------- requests

    async def _on_request(self, method: str, params: Any) -> Any:
        params = params if isinstance(params, dict) else {}
        broker = self._broker()
        if self.isolated is not None and method != "item/tool/requestUserInput":
            return await self._isolated_request(self.isolated, method, params)
        if method == "item/commandExecution/requestApproval":
            return {"decision": await self._approve_command(broker, params)}
        if method == "item/fileChange/requestApproval":
            return {"decision": await self._approve_file_change(broker, params)}
        if method == "item/permissions/requestApproval":
            approved = await self._ask(
                broker,
                ApprovalRequest(
                    tool_call_id=str(params.get("itemId") or "permissions"),
                    tool_name="permissions",
                    arguments={"permissions": params.get("permissions")},
                    reason=str(params.get("reason") or "Codex asks for more permissions"),
                ),
            )
            return {
                "permissions": params.get("permissions") if approved else {},
                "scope": "turn",
            }
        if method == "item/tool/requestUserInput":
            return {"answers": await self._user_input(broker, params)}
        if method == "mcpServer/elicitation/request":
            return await self._elicitation(broker, params)
        if method in {"execCommandApproval", "applyPatchApproval"}:
            return {"decision": "denied"}
        raise MethodNotFound(method)

    async def _isolated_request(
        self, tools: IsolatedTools, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        if method == "item/tool/call":
            if self._turn is None or params.get("threadId") != self.thread_id:
                return _tool_answer(ToolOutcome.text("This turn is over.", is_error=True))
            arguments = params.get("arguments")
            outcome = await tools.call_tool(
                str(params.get("tool") or ""),
                arguments if isinstance(arguments, dict) else {},
                call_id=str(params.get("callId") or "") or None,
            )
            return _tool_answer(outcome)
        # Nothing else can be asked for: Codex has no tools of its own here.
        if method == "item/permissions/requestApproval":
            return {"permissions": {}, "scope": "turn"}
        if method == "mcpServer/elicitation/request":
            return {"action": "decline"}
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            return {"decision": "decline"}
        if method in {"execCommandApproval", "applyPatchApproval"}:
            return {"decision": "denied"}
        raise MethodNotFound(method)

    async def _ask(self, broker: LocalToolBroker, request: ApprovalRequest) -> bool:
        if not broker.has_approver:
            return False
        async with self._prompt_lock:
            return await broker.approve(request)

    async def _approve_command(self, broker: LocalToolBroker, params: dict[str, Any]) -> str:
        if self._mode is CopperMode.ASK:
            return "decline"
        command = str(params.get("command") or "")
        reason = str(params.get("reason") or "Codex wants to run a command outside its sandbox")
        approved = await self._ask(
            broker,
            ApprovalRequest(
                tool_call_id=str(params.get("itemId") or "command"),
                tool_name="execute",
                arguments={"command": command, "cwd": params.get("cwd")},
                reason=reason,
                canonical_name="execute",
            ),
        )
        return "accept" if approved else "decline"

    async def _approve_file_change(self, broker: LocalToolBroker, params: dict[str, Any]) -> str:
        if self._mode is not CopperMode.AGENT:
            return "decline"
        paths = self._file_changes.get(str(params.get("itemId") or ""), [])
        if (
            broker.mode is ApprovalMode.AUTO
            and paths
            and all(
                routine_action("write_file", {"file_path": path}, self.workspace) for path in paths
            )
        ):
            return "accept"
        approved = await self._ask(
            broker,
            ApprovalRequest(
                tool_call_id=str(params.get("itemId") or "patch"),
                tool_name="write_file",
                arguments={"file_path": ", ".join(paths) or "(files)"},
                reason=str(params.get("reason") or "Codex wants to change files"),
                canonical_name="write_file",
            ),
        )
        return "accept" if approved else "decline"

    async def _user_input(self, broker: LocalToolBroker, params: dict[str, Any]) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for question in params.get("questions") or []:
            if not isinstance(question, dict):
                continue
            options = [
                str(option.get("label"))
                for option in question.get("options") or []
                if isinstance(option, dict) and option.get("label")
            ]
            async with self._prompt_lock:
                try:
                    reply = await broker.ask_user(
                        {"question": question.get("question"), "options": options}
                    )
                except Exception:  # noqa: BLE001 - headless: no answer
                    reply = None
            answer = reply.get("answer") if isinstance(reply, dict) else None
            answers[str(question.get("id") or "")] = {"answers": [str(answer)] if answer else []}
        return answers

    async def _elicitation(self, broker: LocalToolBroker, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("serverName") == MCP_SERVER_NAME:
            # Codex asking whether it may call our own tools: the ToolProxy
            # enforces Ask/Plan, and their file writes follow the approval rules.
            return {"action": "accept", "content": _default_content(params)}
        schema = params.get("requestedSchema") if isinstance(params, dict) else None
        properties = (schema or {}).get("properties") if isinstance(schema, dict) else None
        message = str(params.get("message") or "An MCP server asks for input.")
        if not isinstance(properties, dict) or not properties:
            approved = await self._ask(
                broker,
                ApprovalRequest(
                    tool_call_id="elicitation",
                    tool_name=f"mcp:{params.get('serverName')}",
                    arguments={},
                    reason=message,
                ),
            )
            return {"action": "accept" if approved else "decline", "content": {}}
        content: dict[str, Any] = {}
        for key, spec in properties.items():
            spec = spec if isinstance(spec, dict) else {}
            if spec.get("type") == "boolean":
                content[key] = await self._ask(
                    broker,
                    ApprovalRequest(
                        tool_call_id=f"elicitation:{key}",
                        tool_name=f"mcp:{params.get('serverName')}",
                        arguments={},
                        reason=f"{message} ({spec.get('title') or key})",
                    ),
                )
                continue
            options = [str(item) for item in spec.get("enum") or []]
            async with self._prompt_lock:
                try:
                    reply = await broker.ask_user(
                        {"question": f"{message}\n{spec.get('title') or key}", "options": options}
                    )
                except Exception:  # noqa: BLE001 - headless: decline
                    return {"action": "decline"}
            answer = reply.get("answer") if isinstance(reply, dict) else None
            if answer is None:
                return {"action": "decline"}
            content[key] = answer
        return {"action": "accept", "content": content}


def _tool_answer(outcome: ToolOutcome) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for item in outcome.content:
        if item.get("type") == "image":
            url = f"data:{item.get('mimeType') or 'image/png'};base64,{item['data']}"
            items.append({"type": "inputImage", "imageUrl": url})
        else:
            items.append({"type": "inputText", "text": str(item.get("text") or "")})
    return {"success": not outcome.is_error, "contentItems": items}


def _default_content(params: dict[str, Any]) -> dict[str, Any]:
    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    content: dict[str, Any] = {}
    for key, spec in (properties or {}).items():
        if isinstance(spec, dict) and spec.get("type") == "boolean":
            content[key] = True
    return content


class _Translator:
    """``codex app-server`` notifications → CopperPilot events for one turn."""

    def __init__(self, session: CodexSession) -> None:
        self.session = session
        self.turn_id: str | None = None
        self.usage = TurnUsage(model=session.model)
        self.failure: agent_errors.AgentError | None = None
        self.done = False
        self.tools: dict[str, str] = {}
        self.subagents: set[str] = set()
        self.streamed: set[str] = set()
        self.reasoned: set[str] = set()
        self.last_error: dict[str, Any] | None = None
        self.plan_sent = False
        self.last_text = ""
        self.backlog: list[tuple[str, dict[str, Any]]] = []

    def started(self, turn_id: str | None) -> None:
        self.turn_id = turn_id
        backlog, self.backlog = self.backlog, []
        turn = self.session._turn
        for method, params in backlog:
            for event in self.feed(method, params):
                if turn is not None:
                    turn.put(event)
        if self.done and turn is not None:
            turn.end()

    def feed(self, method: str, params: dict[str, Any]) -> list[CopperEvent]:
        turn = params.get("turnId") or (params.get("turn") or {}).get("id")
        if self.turn_id is None and turn is not None:
            # Notifications can arrive before turn/start answers.
            self.backlog.append((method, params))
            return []
        if turn is not None and self.turn_id is not None and turn != self.turn_id:
            return []
        if method == "item/agentMessage/delta":
            self.streamed.add(str(params.get("itemId")))
            return [CopperEvent(EventKind.TEXT, str(params.get("delta") or ""))]
        if method in {"item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}:
            self.reasoned.add(str(params.get("itemId")))
            return [CopperEvent(EventKind.REASONING, str(params.get("delta") or ""))]
        if method == "item/started":
            return self._started(params.get("item") or {})
        if method == "item/completed":
            return self._completed(params.get("item") or {})
        if method == "item/mcpToolCall/progress":
            item = str(params.get("itemId") or "")
            if item in self.subagents:
                return [
                    CopperEvent(EventKind.STATUS, f"CopperPilot subagent: {params.get('message')}")
                ]
            return []
        if method == "turn/plan/updated":
            items = [
                {"content": str(step.get("step")), "status": step.get("status")}
                for step in params.get("plan") or []
                if isinstance(step, dict) and step.get("step")
            ]
            return [todo_event(items)]
        if method == "thread/tokenUsage/updated":
            self._usage(params.get("tokenUsage") or {})
            return []
        if method == "error":
            if params.get("willRetry") is not True and isinstance(params.get("error"), dict):
                self.last_error = params["error"]
            return []
        if method == "turn/completed":
            self._turn_completed(params.get("turn") or {})
            self.done = True
            if (
                self.session._mode is CopperMode.PLAN
                and not self.plan_sent
                and self.failure is None
                and self.last_text.strip()
            ):
                # No separate plan item: the Plan-mode answer is the plan.
                return [plan_event(self.last_text.strip())]
            return []
        return []

    def _usage(self, usage: dict[str, Any]) -> None:
        raw = usage.get("last")
        last: dict[str, Any] = raw if isinstance(raw, dict) else {}

        def number(key: str) -> int:
            value = last.get(key)
            return int(value) if isinstance(value, int) else 0

        self.usage.input_tokens += number("inputTokens")
        self.usage.output_tokens += number("outputTokens")
        self.usage.cached_input_tokens += number("cachedInputTokens")
        total = number("totalTokens") or number("inputTokens") + number("outputTokens")
        if total:
            self.usage.context_tokens = total
        window = usage.get("modelContextWindow")
        if isinstance(window, int) and window > 0:
            self.usage.context_window = window

    def _started(self, item: dict[str, Any]) -> list[CopperEvent]:
        kind = item.get("type")
        identifier = str(item.get("id") or "")
        if kind == "commandExecution":
            self.tools[identifier] = "execute"
            return [tool_request_event(identifier, "execute", {"command": item.get("command")})]
        if kind == "fileChange":
            paths = [
                str(change.get("path"))
                for change in item.get("changes") or []
                if isinstance(change, dict) and change.get("path")
            ]
            self.session._file_changes[identifier] = paths
            self.tools[identifier] = "edit_file"
            return [
                tool_request_event(
                    identifier, "edit_file", {"file_path": ", ".join(paths) or "(files)"}
                )
            ]
        if kind == "mcpToolCall":
            server, tool = str(item.get("server") or ""), str(item.get("tool") or "")
            raw_arguments = item.get("arguments")
            arguments: dict[str, Any] = raw_arguments if isinstance(raw_arguments, dict) else {}
            if server == MCP_SERVER_NAME and tool == SUBAGENT_TOOL:
                self.subagents.add(identifier)
                task = str(arguments.get("task") or "CopperPilot subagent")
                return [
                    subagent_event(identifier, task=task.splitlines()[0][:120], status="running")
                ]
            name = tool if server == MCP_SERVER_NAME else f"{server}.{tool}"
            self.tools[identifier] = name
            return [tool_request_event(identifier, name, arguments)]
        if kind == "dynamicToolCall":
            name, arguments = shown_call(str(item.get("tool") or ""), item.get("arguments"))
            self.tools[identifier] = name
            return [tool_request_event(identifier, name, arguments)]
        if kind == "webSearch":
            self.tools[identifier] = "web_search"
            return [tool_request_event(identifier, "web_search", {"query": item.get("query")})]
        if kind == "collabAgentToolCall" and item.get("tool") == "spawnAgent":
            self.subagents.add(identifier)
            task = str(item.get("prompt") or "Codex subagent")
            return [subagent_event(identifier, task=task.splitlines()[0][:120], status="running")]
        return []

    def _completed(self, item: dict[str, Any]) -> list[CopperEvent]:
        kind = item.get("type")
        identifier = str(item.get("id") or "")
        status = str(item.get("status") or "")
        failed = status in {"failed", "declined"}
        if kind == "plan" and item.get("text") and self.session._mode is CopperMode.PLAN:
            self.plan_sent = True
            return [plan_event(str(item["text"]))]
        if kind == "agentMessage" and item.get("text"):
            self.last_text = str(item["text"])
        if kind == "agentMessage" and identifier not in self.streamed and item.get("text"):
            return [CopperEvent(EventKind.TEXT, str(item["text"]))]
        if kind == "reasoning" and identifier not in self.reasoned:
            summary = "\n".join(str(part) for part in item.get("summary") or [] if part)
            return [CopperEvent(EventKind.REASONING, summary)] if summary else []
        if identifier in self.subagents:
            if kind == "mcpToolCall":
                text = _mcp_text(item.get("result")) or _mcp_error(item.get("error"))
                failed = failed or bool(item.get("error"))
            else:
                states = item.get("agentsStates") or {}
                text = "\n".join(
                    str(state.get("message") or "")
                    for state in states.values()
                    if isinstance(state, dict)
                )
            return [
                subagent_event(
                    identifier,
                    status="failed" if failed else "success",
                    **({"error": text or "Failed."} if failed else {"output": text}),
                )
            ]
        name = self.tools.pop(identifier, None)
        if name is None:
            return []
        if kind == "commandExecution":
            code = item.get("exitCode")
            output = str(item.get("aggregatedOutput") or "")
            if status == "declined":
                output = output or "Declined by the user."
            return [
                tool_result_event(
                    identifier,
                    name,
                    output,
                    error=failed and not isinstance(code, int),
                    exit_code=code if isinstance(code, int) else None,
                )
            ]
        if kind == "fileChange":
            text = "\n".join(
                f"{change.get('path')}"
                for change in item.get("changes") or []
                if isinstance(change, dict)
            )
            return [
                tool_result_event(
                    identifier, name, "Declined." if status == "declined" else text, error=failed
                )
            ]
        if kind == "mcpToolCall":
            error = item.get("error")
            if error:
                return [tool_result_event(identifier, name, _mcp_error(error), error=True)]
            return [tool_result_event(identifier, name, _mcp_text(item.get("result")))]
        if kind == "dynamicToolCall":
            text = "\n".join(
                str(part.get("text") or "") if part.get("type") == "inputText" else "[image]"
                for part in item.get("contentItems") or []
                if isinstance(part, dict)
            )
            failed = failed or item.get("success") is False
            return [tool_result_event(identifier, name, text, error=failed)]
        if kind == "webSearch":
            return [tool_result_event(identifier, name, str(item.get("query") or ""))]
        return []

    def _turn_completed(self, turn: dict[str, Any]) -> None:
        status = turn.get("status")
        if status == "interrupted":
            return
        error = turn.get("error") if isinstance(turn.get("error"), dict) else self.last_error
        if status != "failed" and error is None:
            return
        error = error or {}
        message = str(error.get("message") or "Codex turn failed.")
        kind = _error_info_kind(error.get("codexErrorInfo"))
        logger.info("Codex turn failed (class=%s): %s", kind, message[:300])
        if kind == "unauthorized":
            self.failure = agent_errors.auth_required(Provider.CODEX, message)
        elif kind in {"usageLimitExceeded", "rateLimitExceeded", "sessionBudgetExceeded"}:
            self.failure = agent_errors.usage_limit(
                Provider.CODEX, self.session.usage_limit_reset(), detail=message
            )
        elif kind == "serverOverloaded":
            self.failure = agent_errors.overloaded(Provider.CODEX)
        elif kind == "contextWindowExceeded":
            self.failure = agent_errors.context_full(Provider.CODEX)
        else:
            self.failure = agent_errors.classify_message(Provider.CODEX, message)


def _mcp_text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    parts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
        elif isinstance(item, dict) and item.get("type") == "image":
            parts.append("[image]")
    return "\n".join(parts) or json.dumps(result.get("structuredContent") or "", default=str)


def _mcp_error(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or "Tool failed.")
    return str(error or "Tool failed.")


def make_codex_session(
    selection: AgentSelection,
    *,
    workspace: Path,
    proxy: ToolProxy,
    broker: Callable[[], LocalToolBroker],
) -> CodexSession:
    path = find_codex()
    if path is None:
        raise agent_errors.not_installed(Provider.CODEX, CODEX_BINARY)
    return CodexSession(selection, workspace=workspace, proxy=proxy, broker=broker, codex_path=path)


__all__ = [
    "CLIENT_NAME",
    "CodexSession",
    "account_label",
    "app_server_argv",
    "client_info",
    "codex_status",
    "find_codex",
    "list_codex_models",
    "make_codex_session",
    "mcp_server_config",
    "turn_policy",
]
