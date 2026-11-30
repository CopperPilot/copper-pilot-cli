"""``copper-pilot mcp install``: register with Claude Code, log in, tell the user to restart."""

from __future__ import annotations

import subprocess
import time
from typing import Any

import pytest

from copper_pilot_cli.agents import install
from copper_pilot_cli.copper_auth import DeviceCredential, LoginFlow

CREDENTIAL = DeviceCredential(
    api_key="cf_live_x", fingerprint="fp", base_url="https://copperpilot.ai"
)


class FakeLogin:
    approve = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    async def start(self) -> LoginFlow:
        return LoginFlow(
            "tok123456",
            "https://copperpilot.ai/createKey?flow_token=tok123456",
            "fp",
            time.monotonic(),
            300,
        )

    async def wait(self, flow: LoginFlow, timeout: float | None = None) -> DeviceCredential | None:  # noqa: ASYNC109
        del flow, timeout
        return CREDENTIAL if FakeLogin.approve else None


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(install.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(
        install,
        "_run",
        lambda argv: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    monkeypatch.setattr(install, "DeviceLogin", FakeLogin)
    monkeypatch.setattr(install, "open_url_quietly", lambda url: True)
    FakeLogin.approve = False
    return calls


async def test_install_registers_user_scope_and_says_restart(claude, monkeypatch) -> None:
    async def logged_in() -> bool:
        return True

    monkeypatch.setattr(install, "_logged_in", logged_in)
    lines: list[str] = []
    assert await install.install(out=lines.append) == 0
    add = next(call for call in claude if call[1:3] == ["mcp", "add"])
    assert add[3:5] == ["--scope", "user"] and "copperpilot" in add
    assert add[-1] == "mcp"
    text = "\n".join(lines)
    assert "Already logged in" in text
    assert "Restart Claude Code" in text and "NEXT STEPS (tell the user)" in text


async def test_install_login_done(claude, monkeypatch) -> None:
    async def logged_in() -> bool:
        return False

    monkeypatch.setattr(install, "_logged_in", logged_in)
    FakeLogin.approve = True
    lines: list[str] = []
    assert await install.install(out=lines.append) == 0
    text = "\n".join(lines)
    assert "createKey?flow_token=tok123456" in text and "Logged in to CopperPilot." in text


async def test_install_login_pending_detaches_a_waiter(claude, monkeypatch) -> None:
    async def logged_in() -> bool:
        return False

    detached: list[LoginFlow] = []
    monkeypatch.setattr(install, "_logged_in", logged_in)
    monkeypatch.setattr(install, "_detach_waiter", lambda flow: detached.append(flow) or True)
    lines: list[str] = []
    assert await install.install(out=lines.append) == 0
    text = "\n".join(lines)
    assert detached and detached[0].token == "tok123456"  # noqa: S105 - fake flow token
    assert "picks up the login on its own" in text and "Restart Claude Code" in text


async def test_wait_flow_from_env_finishes_the_login(monkeypatch) -> None:
    monkeypatch.setattr(install, "DeviceLogin", FakeLogin)
    FakeLogin.approve = True
    monkeypatch.setenv(install.FLOW_ENV, f"tok123456|fp|{time.time() + 120:.0f}")
    assert await install.wait_flow_from_env() == 0
    monkeypatch.setenv(install.FLOW_ENV, f"tok123456|fp|{time.time() - 5:.0f}")
    assert await install.wait_flow_from_env() == 1
    monkeypatch.setenv(install.FLOW_ENV, "garbage")
    assert await install.wait_flow_from_env() == 2


def test_install_without_claude_prints_the_manual_command(monkeypatch) -> None:
    monkeypatch.setattr(install.shutil, "which", lambda name: None)
    ok, message = install.register_claude()
    assert not ok and "claude mcp add --scope user copperpilot --" in message


def test_parser_accepts_install(monkeypatch) -> None:
    from copper_pilot_cli.copper_main import command_parser

    args = command_parser("mcp").parse_args(["install", "--no-login", "--scope", "project"])
    assert args.action == "install" and args.no_login and args.scope == "project"
    assert command_parser("mcp").parse_args([]).action is None
    assert command_parser("auth").parse_args(["login", "--wait-flow"]).wait_flow


async def test_env_follows_the_server_name(claude, monkeypatch) -> None:
    """Claude Code's -e is variadic: before the name it swallows it (ST-35 candidate4)."""
    monkeypatch.setenv("COPPER_PILOT_API_URL", "http://localhost")
    ok, _message = install.register_claude()
    assert ok
    add = next(call for call in claude if call[1:3] == ["mcp", "add"])
    name = add.index("copperpilot")
    assert add[name + 1 : name + 3] == ["-e", "COPPER_PILOT_API_URL=http://localhost"]
    assert add[name + 3] == "--"


async def test_restart_step_is_printed_even_when_registration_fails(claude, monkeypatch) -> None:
    async def logged_in() -> bool:
        return True

    monkeypatch.setattr(install, "_logged_in", logged_in)
    monkeypatch.setattr(
        install, "_run", lambda argv: subprocess.CompletedProcess(argv, 1, "", "boom")
    )
    lines: list[str] = []
    assert await install.install(out=lines.append) == 1
    text = "\n".join(lines)
    assert "Register the server" in text and "claude mcp add --scope user copperpilot" in text
    assert "Restart Claude Code" in text
