"""``copper-pilot mcp``: CopperPilot's tools for your own agent over stdio MCP.

Two modes:

* ``--relay <address>`` (how the TUI launches it for Codex): a thin stdio
  server that forwards to the TUI process, which owns the chat's tool socket,
  approval prompts and subagent cards. The relay token comes from the
  environment, never argv.
* standalone (``copper-pilot mcp``, any MCP host): opens its own tool socket
  with the stored CopperPilot login, or offers ``copperpilot_login`` until the
  user logs in (``agents/standalone.py``). Reads run freely; writes and shell
  follow ``--approval`` (``auto`` by default, ``yolo`` when asked). Nobody can
  answer a prompt here, so what Auto would ask about is refused.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from copper_pilot_cli.agents.mcp_server import relay_backend_from_env, serve_stdio
from copper_pilot_cli.copper_tools import ApprovalMode


def run_tools_session(args: argparse.Namespace) -> int:
    if args.relay:
        asyncio.run(serve_stdio(relay_backend_from_env(args.relay)))
        return 0
    from copper_pilot_cli.agents.standalone import StandaloneBackend, startup_instructions
    from copper_pilot_cli.copper_mcp import resolve_workspace

    try:
        workspace = resolve_workspace(args.workspace)
    except (FileNotFoundError, NotADirectoryError) as exc:
        print(f"copper-pilot: {exc}", file=sys.stderr)
        return 2
    backend = StandaloneBackend(
        workspace,
        approval=ApprovalMode.YOLO if args.approval == "yolo" else ApprovalMode.AUTO,
        provider=args.provider or "mcp",
        model=args.model or "",
        conversation_id=args.conversation_id or str(uuid.uuid4()),
    )

    async def main() -> None:
        try:
            await serve_stdio(backend, instructions=await startup_instructions(backend))
        finally:
            await backend.aclose()

    asyncio.run(main())
    return 0


__all__ = ["run_tools_session"]
