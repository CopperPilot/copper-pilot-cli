"""``copper-pilot mcp``: CopperPilot's design tools for any MCP host (Claude Code, Cursor, Codex).

The same tools the CopperPilot CLI and desktop app give a Claude Agent or
Codex chat (bring your own agent): every design read, edit, check and
research tool from the tool socket, the playbook, and the optional
``copperpilot_subagent``. Two local tools are added:

* ``copperpilot_login``: CopperPilot's browser device login, run from the
  host. Before login only it and ``copperpilot_status`` are listed; once the
  user approves the device the server connects and sends
  ``notifications/tools/list_changed`` so the host loads the design tools
  without a restart.
* ``copperpilot_status``: login state, workspace, discovered design files.

An MCP host does not tell its servers when a turn ends, so staged Altium
edits are applied after each edit call instead of at turn end.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from pathlib import Path
from typing import Any

from copper_pilot_cli._version import __version__
from copper_pilot_cli.agents.mcp_server import INSTRUCTIONS, ProgressFn
from copper_pilot_cli.agents.tool_proxy import ToolOutcome, ToolProxy
from copper_pilot_cli.agents.tools_session import ToolSessionClient, ToolSessionError
from copper_pilot_cli.copper_auth import (
    AuthenticationError,
    DeviceCredential,
    DeviceLogin,
    LoginFlow,
    load_credential,
    open_url_quietly,
)
from copper_pilot_cli.copper_config import api_base_url
from copper_pilot_cli.copper_preferences import shell_auto_allow_settings
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker
from copper_pilot_cli.copper_workspace import discover_workspace

logger = logging.getLogger(__name__)

LOGIN_TOOL = "copperpilot_login"
STATUS_TOOL = "copperpilot_status"
# How long one copperpilot_login call waits for the user before it returns.
FIRST_WAIT_SECONDS = 20.0
NEXT_WAIT_SECONDS = 240.0
STARTUP_CONNECT_SECONDS = 20.0

LOGGED_OUT_INSTRUCTIONS = (
    "CopperPilot: electronics design tools (KiCad and Altium schematics, PCBs, "
    "libraries, ERC/DRC, routing, part research). The user is not logged in to "
    "CopperPilot yet, so only copperpilot_login and copperpilot_status are listed. "
    "When the user wants CopperPilot, call copperpilot_login: it opens the "
    "CopperPilot sign-in page in the user's browser (a free account can be created "
    "there) and returns the link. Show the link to the user, ask them to finish in "
    "the browser, then call copperpilot_login again to wait for it. After login the "
    "design tools appear (if they do not, ask the user to run /mcp and reconnect "
    "copperpilot); read the guide resource copperpilot://guide before designing."
)

LOGIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "open_browser": {
            "type": "boolean",
            "default": True,
            "description": (
                "Open the sign-in page in the user's browser (false: only return the link)."
            ),
        },
        "restart": {
            "type": "boolean",
            "default": False,
            "description": "Start a new login (a new link) instead of waiting on the current one.",
        },
    },
}
STATUS_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

LOGIN_DESCRIPTION = (
    "Log the user in to CopperPilot (needed once per machine). Opens the CopperPilot "
    "sign-in page in the user's browser, where they sign in or create a free account "
    "and approve this device. Returns the link to show the user if it is still "
    "pending; call it again after the user says they finished to wait for the "
    "approval. When it succeeds, the CopperPilot design tools become available."
)
STATUS_DESCRIPTION = (
    "CopperPilot status: whether the user is logged in (and to which server), the "
    "workspace folder the tools work in, the schematic / PCB files found there, the "
    "CLI version and how many design tools are loaded. Makes no design changes."
)


def _local_tool(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": schema,
        "readOnly": name == STATUS_TOOL,
        "alwaysLoad": True,
    }


def _safe_credential() -> DeviceCredential | None:
    try:
        credential = load_credential()
    except AuthenticationError:
        return None
    if credential is None:
        return None
    # A login stored for another server (e.g. a dev stack) does not count here.
    if credential.base_url.rstrip("/") != api_base_url().rstrip("/"):
        return None
    return credential


class StandaloneBackend:
    """Tool backend for ``copper-pilot mcp``: login-aware, owns its tool socket."""

    def __init__(
        self,
        workspace: Path,
        *,
        approval: ApprovalMode = ApprovalMode.AUTO,
        provider: str = "",
        model: str = "",
        conversation_id: str | None = None,
        session_factory: Any = ToolSessionClient,
        login_factory: Any = DeviceLogin,
        open_url: Any = open_url_quietly,
    ) -> None:
        self.workspace = workspace
        self.approval = approval
        self.provider = provider
        self.model = model
        self.conversation_id = conversation_id or str(uuid.uuid4())
        self.session_factory = session_factory
        self.login_factory = login_factory
        self.open_url = open_url
        self.tools_changed = False
        self.credential: DeviceCredential | None = _safe_credential()
        self.proxy: ToolProxy | None = None
        self.session: ToolSessionClient | None = None
        self.connect_error: str | None = None
        self._flow: LoginFlow | None = None
        self._login_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()

    # ------------------------------------------------------------ session

    def _broker(self) -> LocalToolBroker:
        normal_shell, dangerous_shell = shell_auto_allow_settings()
        return LocalToolBroker(
            self.workspace,
            mode=self.approval,
            always_allow_shell_commands=normal_shell,
            always_allow_dangerous_shell_commands=dangerous_shell,
            # Design files written by CopperPilot's own edit tools (inside the
            # workspace) are routine under Auto, as in a Claude Agent chat:
            # nobody can approve a prompt over MCP, so they would be refused.
            routine_kicad_writes=True,
            # Skill installers (install_kicad_autorouter, ...) write their code
            # under .copperpilot/skills/; the host approved that tool call.
            routine_skill_writes=True,
            cas_writes=True,
        )

    async def connect(self) -> bool:
        """Open the tool socket with the stored login; False (with ``connect_error``) if not."""
        async with self._connect_lock:
            if self.proxy is not None:
                return True
            if self.credential is None:
                return False
            broker = self._broker()
            session = self.session_factory(
                self.credential,
                workspace=self.workspace,
                conversation_id=self.conversation_id,
                executor=broker.execute,
                agent={"provider": self.provider or "mcp", "model": self.model},
                turn_end=True,
            )
            proxy = ToolProxy(session, workspace=self.workspace, broker=broker)
            try:
                await proxy.start()
            except ToolSessionError as exc:
                with contextlib.suppress(Exception):
                    await session.aclose()
                self.connect_error = str(exc)
                if exc.status in {401, 403}:
                    # The stored key was revoked or expired: log in again.
                    self.credential = None
                return False
            self.session, self.proxy, self.connect_error = session, proxy, None
            return True

    async def aclose(self) -> None:
        if self.session is not None:
            await self.session.aclose()

    @property
    def logged_in(self) -> bool:
        return self.credential is not None

    # ------------------------------------------------------- ToolBackend

    async def list_tools(self) -> list[dict[str, Any]]:
        status = _local_tool(STATUS_TOOL, STATUS_DESCRIPTION, STATUS_SCHEMA)
        if await self.connect():
            assert self.proxy is not None
            return [*await self.proxy.list_tools(), status]
        return [_local_tool(LOGIN_TOOL, LOGIN_DESCRIPTION, LOGIN_SCHEMA), status]

    async def read_guide(self) -> str:
        if await self.connect():
            assert self.proxy is not None
            return self.proxy.guide
        return LOGGED_OUT_INSTRUCTIONS

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, progress: ProgressFn | None = None
    ) -> ToolOutcome:
        if name == LOGIN_TOOL:
            return await self.login(arguments, progress=progress)
        if name == STATUS_TOOL:
            return ToolOutcome.text(self.status_text())
        if not await self.connect():
            return ToolOutcome.text(self._not_connected(), is_error=True)
        assert self.proxy is not None and self.session is not None
        outcome = await self.proxy.call_tool(name, arguments, progress=progress)
        if not outcome.is_error and not self.proxy.read_only(name):
            # No turn ends reach an MCP server: apply staged (Altium) edits now.
            note = await self.session.send_turn_end(f"mcp-{uuid.uuid4().hex[:12]}")
            if note:
                outcome.content.append({"type": "text", "text": note})
        return outcome

    def _not_connected(self) -> str:
        if self.credential is None:
            return "CopperPilot login is required: call copperpilot_login first."
        return f"CopperPilot tools are unavailable: {self.connect_error or 'not connected'}"

    # ------------------------------------------------------------- status

    def status_text(self) -> str:
        context = discover_workspace(self.workspace)
        lines = [
            f"CopperPilot CLI {__version__}",
            f"Server: {api_base_url()}",
            "Logged in: yes" if self.credential else "Logged in: no (call copperpilot_login)",
            f"Workspace: {self.workspace}",
            f"Schematic: {context.schematic_path or 'none found'}",
            f"PCB: {context.pcb_path or 'none found'}",
        ]
        if self.proxy is not None:
            lines.append(f"Design tools: {len(self.proxy.tool_names())} loaded")
        elif self.connect_error:
            lines.append(f"Design tools: unavailable ({self.connect_error})")
        if self._flow is not None and not self._flow.expired and self.credential is None:
            lines.append(f"Login pending: {self._flow.url}")
        return "\n".join(lines)

    # -------------------------------------------------------------- login

    async def login(self, arguments: dict[str, Any], *, progress: ProgressFn | None) -> ToolOutcome:
        async with self._login_lock:
            if self.credential is not None and not arguments.get("restart"):
                if await self.connect():
                    return ToolOutcome.text(self._logged_in_text(already=True))
                if self.credential is not None:
                    return ToolOutcome.text(self._not_connected(), is_error=True)
            login = self.login_factory(client_version=__version__)
            fresh = self._flow is None or self._flow.expired or bool(arguments.get("restart"))
            try:
                if fresh:
                    self._flow = await login.start()
                    opened = False
                    if arguments.get("open_browser", True) is not False:
                        opened = bool(self.open_url(self._flow.url))
                    if progress is not None:
                        await progress("Waiting for the user to approve CopperPilot in the browser")
                    wait = FIRST_WAIT_SECONDS
                else:
                    opened = True
                    if progress is not None:
                        await progress("Waiting for the user to approve CopperPilot in the browser")
                    wait = NEXT_WAIT_SECONDS
                assert self._flow is not None
                credential = await login.wait(self._flow, timeout=wait)
            except AuthenticationError as exc:
                self._flow = None
                return ToolOutcome.text(
                    f"CopperPilot login failed: {exc} Call copperpilot_login again for a new link.",
                    is_error=True,
                )
            except Exception as exc:  # noqa: BLE001 - network errors go back to the agent
                return ToolOutcome.text(
                    f"Could not reach CopperPilot at {api_base_url()} "
                    f"({type(exc).__name__}: {exc}).",
                    is_error=True,
                )
            if credential is None:
                return ToolOutcome.text(self._pending_text(self._flow.url, opened, fresh))
            self._flow = None
            self.credential = credential
            if not await self.connect():
                return ToolOutcome.text(
                    "Logged in to CopperPilot, but the design tools could not connect: "
                    f"{self.connect_error}",
                    is_error=True,
                )
            self.tools_changed = True
            return ToolOutcome.text(self._logged_in_text(already=False))

    @staticmethod
    def _pending_text(url: str, opened: bool, fresh: bool) -> str:
        where = (
            "The CopperPilot sign-in page is open in the user's browser"
            if opened
            else "Could not open a browser here"
        )
        return (
            f"Login pending. {where}. Show the user this link (it works in any browser on "
            f"any device):\n\n{url}\n\n"
            "Tell the user to sign in there (or create a free CopperPilot account with "
            "Google or email) and approve this device, then tell you when it is done. "
            "Then call copperpilot_login again; it waits for the approval."
            + ("" if fresh else " The same link is still valid.")
        )

    def _logged_in_text(self, *, already: bool) -> str:
        count = len(self.proxy.tool_names()) if self.proxy is not None else 0
        head = (
            "Already logged in to CopperPilot."
            if already
            else "Logged in to CopperPilot; this device is approved."
        )
        return (
            f"{head} {count} CopperPilot design tools are available (names start with "
            "the server's prefix, e.g. mcp__copperpilot__query_design in Claude Code; if "
            "they are not listed yet, ask the user to run /mcp and reconnect copperpilot). "
            f"Workspace: {self.workspace}. Before designing, read the guide resource "
            "copperpilot://guide and call read_copperpilot_playbook as it says."
        )


async def startup_instructions(backend: StandaloneBackend) -> str:
    """The MCP ``instructions``: the CopperPilot guide when logged in, else how to log in."""
    if not backend.logged_in:
        return LOGGED_OUT_INSTRUCTIONS
    try:
        async with asyncio.timeout(STARTUP_CONNECT_SECONDS):
            connected = await backend.connect()
    except TimeoutError:
        connected = False
    if not connected or backend.proxy is None:
        return INSTRUCTIONS
    guide = backend.proxy.guide.strip()
    return f"{INSTRUCTIONS}\n\n{guide}" if guide else INSTRUCTIONS


__all__ = [
    "LOGIN_TOOL",
    "STATUS_TOOL",
    "StandaloneBackend",
    "startup_instructions",
]
