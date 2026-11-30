"""``copper-pilot mcp install``: register the CopperPilot MCP server with Claude Code and log in.

One command an agent can run when the user says "install the CopperPilot MCP"
(the ST-35 onboarding story found that Claude, following a multi-step README,
registered the server but never ran the login and never told the user to
restart). It:

1. registers ``copper-pilot mcp`` with ``claude mcp add --scope user`` using
   this installation's absolute path (works even when the tool's bin folder is
   not on ``PATH``);
2. logs in unless a valid login exists: prints the sign-in link, opens the
   browser and waits a short while. If the user is not done by then, a
   detached helper keeps waiting on the same link (up to its expiry) and stores
   the login when the user approves, so the command returns before an agent's
   shell timeout;
3. ends with what the user must do next, worded for the agent to relay:
   restart Claude Code.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from copper_pilot_cli.copper_auth import (
    AuthenticationError,
    DeviceLogin,
    LoginFlow,
    load_credential,
    open_url_quietly,
    validate_credential,
)
from copper_pilot_cli.copper_config import api_base_url

SERVER_NAME = "copperpilot"
# Under Claude Code's default 2-minute shell timeout, with room to spare.
FOREGROUND_WAIT_SECONDS = 90.0
FLOW_ENV = "COPPER_PILOT_LOGIN_FLOW"  # token|fingerprint|expires_at_epoch (env, never argv)


def server_command() -> list[str]:
    """How Claude Code should start this installation's MCP server."""
    script = shutil.which("copper-pilot")
    here = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    if here is not None and here.name in {"copper-pilot", "copper-pilot-cli"} and here.exists():
        return [str(here), "mcp"]
    if script:
        return [str(Path(script).resolve()), "mcp"]
    return [sys.executable, "-m", "copper_pilot_cli", "mcp"]


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the user's own claude binary
        argv, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL
    )


def register_claude(scope: str = "user") -> tuple[bool, str]:
    """``claude mcp add`` (replacing an older ``copperpilot`` entry); (ok, message)."""
    claude = shutil.which("claude")
    command = server_command()
    if claude is None:
        return False, (
            "Claude Code (`claude`) is not on PATH. Register the server by hand: "
            f"claude mcp add --scope {scope} {SERVER_NAME} -- {' '.join(command)}"
        )
    with contextlib.suppress(Exception):
        _run([claude, "mcp", "remove", "--scope", scope, SERVER_NAME])
    env_args: list[str] = []
    if os.environ.get("COPPER_PILOT_API_URL"):
        # A non-default server (development, e2e) must reach the MCP process too.
        env_args = ["-e", f"COPPER_PILOT_API_URL={os.environ['COPPER_PILOT_API_URL']}"]
    # ``-e`` takes several values in Claude Code: it must follow the server name,
    # or it swallows the name (ST-35 candidate4).
    result = _run([claude, "mcp", "add", "--scope", scope, SERVER_NAME, *env_args, "--", *command])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return False, (
            f"`claude mcp add` failed ({detail[-1] if detail else result.returncode}). "
            f"Run: claude mcp add --scope {scope} {SERVER_NAME} -- {' '.join(command)}"
        )
    return True, f"Registered the `{SERVER_NAME}` MCP server for Claude Code ({scope} scope)."


async def _logged_in() -> bool:
    try:
        credential = load_credential()
    except AuthenticationError:
        return False
    if credential is None or credential.base_url.rstrip("/") != api_base_url().rstrip("/"):
        return False
    try:
        return await validate_credential(credential)
    except Exception:  # noqa: BLE001 - offline: keep the stored login
        return True


def _detach_waiter(flow: LoginFlow) -> bool:
    """Keep waiting on ``flow`` in a detached process; True if it started."""
    expires_at = time.time() + max(0.0, flow.expires_in - (time.monotonic() - flow.started))
    env = dict(os.environ)
    env[FLOW_ENV] = f"{flow.token}|{flow.fingerprint}|{expires_at:.0f}"
    try:
        subprocess.Popen(  # noqa: S603 - this CLI itself
            [sys.executable, "-m", "copper_pilot_cli", "auth", "login", "--wait-flow"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return False
    return True


async def wait_flow_from_env() -> int:
    """``auth login --wait-flow``: finish a login another process started (detached helper)."""
    raw = os.environ.get(FLOW_ENV, "")
    try:
        token, fingerprint, expires_at = raw.split("|")
        remaining = float(expires_at) - time.time()
    except ValueError:
        return 2
    if remaining <= 0:
        return 1
    flow = LoginFlow(
        token=token, url="", fingerprint=fingerprint, started=time.monotonic(), expires_in=remaining
    )
    try:
        credential = await DeviceLogin().wait(flow)
    except (AuthenticationError, OSError):
        return 1
    except Exception:  # noqa: BLE001 - detached: nothing to report to
        return 1
    return 0 if credential is not None else 1


async def login_step(out: Any, *, wait_seconds: float = FOREGROUND_WAIT_SECONDS) -> str:
    """Log in if needed; 'already', 'done' or 'pending'."""
    if await _logged_in():
        out(f"Already logged in to CopperPilot ({api_base_url()}).")
        return "already"
    login = DeviceLogin()
    flow = await login.start()
    opened = open_url_quietly(flow.url)
    out(
        "CopperPilot login: "
        + (
            "a sign-in page is opening in your browser."
            if opened
            else "open this link in a browser."
        )
    )
    out(f"  {flow.url}")
    out("Sign in or create a free CopperPilot account (Google or email), then approve this device.")
    credential = await login.wait(flow, timeout=wait_seconds)
    if credential is not None:
        out("Logged in to CopperPilot.")
        return "done"
    if _detach_waiter(flow):
        return "pending"
    out("Login not finished; run `copper-pilot auth login` after approving.")
    return "pending"


async def install(*, scope: str = "user", login: bool = True, out: Any = print) -> int:
    ok, message = register_claude(scope)
    out(message)
    state = "skipped"
    if login:
        try:
            state = await login_step(out)
        except Exception as exc:  # noqa: BLE001 - the registration still stands
            out(f"Login could not start ({type(exc).__name__}: {exc}).")
            state = "failed"
    out("")
    out("NEXT STEPS (tell the user):")
    step = 1
    if state == "pending":
        out(
            f"{step}. Finish signing in at the link above and approve this device; this "
            "computer picks up the login on its own (within 15 minutes)."
        )
        step += 1
    elif state in {"failed", "skipped"}:
        out(
            f"{step}. Log in: run `copper-pilot auth login` (or, after the restart, ask Claude "
            "to use the copperpilot_login tool)."
        )
        step += 1
    if not ok:
        out(f"{step}. Register the server: {message}")
        step += 1
    out(
        f"{step}. Restart Claude Code to load CopperPilot: type /exit, then run `claude` "
        "again in your project folder. Check with /mcp (copperpilot: connected)."
    )
    step += 1
    out(
        f'{step}. Then ask, for example: "Use CopperPilot to design a breakout board for '
        'an MPU6050" or "Review my KiCad board with CopperPilot".'
    )
    return 0 if ok else 1


def run_install(args: Any) -> int:
    return asyncio.run(install(scope=args.scope, login=not args.no_login))


__all__ = ["install", "register_claude", "run_install", "server_command", "wait_flow_from_env"]
