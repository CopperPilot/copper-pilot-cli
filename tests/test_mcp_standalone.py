"""``copper-pilot mcp``: login inside the MCP host, then the design tools."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from copper_pilot_cli.agents import standalone
from copper_pilot_cli.agents.mcp_server import build_mcp_server
from copper_pilot_cli.agents.standalone import (
    LOGGED_OUT_INSTRUCTIONS,
    LOGIN_TOOL,
    STATUS_TOOL,
    StandaloneBackend,
    startup_instructions,
)
from copper_pilot_cli.agents.tools_session import ToolSessionError
from copper_pilot_cli.copper_auth import DeviceCredential, LoginFlow

BASE = "https://copperpilot.ai"
CREDENTIAL = DeviceCredential(api_key="cf_live_x", fingerprint="fp", base_url=BASE)
TOOLS = [
    {"name": "query_design", "description": "Read", "input_schema": {"type": "object"}},
    {"name": "apply_kicad_schematic_batch", "description": "Edit", "read_only": False},
]


class FakeSession:
    instances: list[FakeSession] = []
    fail: ToolSessionError | None = None

    def __init__(self, credential: DeviceCredential, **kwargs: Any) -> None:
        self.credential = credential
        self.kwargs = kwargs
        self.tools = list(TOOLS)
        self.guide = "# CopperPilot tools\nguide body"
        self.on_progress = None
        self.calls: list[str] = []
        self.turn_ends: list[str] = []
        self.closed = False
        FakeSession.instances.append(self)

    async def start(self) -> None:
        if FakeSession.fail is not None:
            raise FakeSession.fail

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        return {"ok": True, "content": [{"type": "text", "text": f"{name} ok"}]}

    async def send_turn_end(self, turn_id: str) -> str | None:
        self.turn_ends.append(turn_id)
        return None

    async def aclose(self) -> None:
        self.closed = True


class FakeLogin:
    approve_after = 1  # wait() calls before the user approves
    waits = 0
    started = 0

    def __init__(self, client_version: str = "") -> None:
        del client_version

    async def start(self) -> LoginFlow:
        FakeLogin.started += 1
        return LoginFlow(
            token=f"tok{FakeLogin.started}",
            url=f"{BASE}/createKey?flow_token=tok{FakeLogin.started}",
            fingerprint="fp",
            started=time.monotonic(),
            expires_in=300,
        )

    async def wait(self, flow: LoginFlow, timeout: float | None = None) -> DeviceCredential | None:  # noqa: ASYNC109
        del flow, timeout
        FakeLogin.waits += 1
        return CREDENTIAL if FakeLogin.waits > FakeLogin.approve_after else None


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSession.instances = []
    FakeSession.fail = None
    FakeLogin.approve_after, FakeLogin.waits, FakeLogin.started = 1, 0, 0
    monkeypatch.setattr(standalone, "api_base_url", lambda: BASE)


def _backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential=None, opened=None):
    monkeypatch.setattr(standalone, "load_credential", lambda: credential)
    opened = [] if opened is None else opened
    return StandaloneBackend(
        tmp_path,
        session_factory=FakeSession,
        login_factory=FakeLogin,
        open_url=lambda url: opened.append(url) or True,
    )


async def test_logged_out_lists_only_login_and_status(tmp_path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    names = [tool["name"] for tool in await backend.list_tools()]
    assert names == [LOGIN_TOOL, STATUS_TOOL]
    assert await startup_instructions(backend) == LOGGED_OUT_INSTRUCTIONS
    outcome = await backend.call_tool("query_design", {})
    assert outcome.is_error and "copperpilot_login" in outcome.plain()
    assert "Logged in: no" in (await backend.call_tool(STATUS_TOOL, {})).plain()


async def test_login_returns_link_then_connects_and_flags_tool_change(
    tmp_path, monkeypatch
) -> None:
    opened: list[str] = []
    backend = _backend(tmp_path, monkeypatch, opened=opened)
    first = await backend.call_tool(LOGIN_TOOL, {})
    assert not first.is_error
    assert "Login pending" in first.plain() and f"{BASE}/createKey?flow_token=tok1" in first.plain()
    assert opened == [f"{BASE}/createKey?flow_token=tok1"]
    assert backend.tools_changed is False
    # The user approved in the browser; the second call waits on the same flow.
    second = await backend.call_tool(LOGIN_TOOL, {})
    assert not second.is_error and "Logged in to CopperPilot" in second.plain()
    assert FakeLogin.started == 1 and len(opened) == 1
    assert backend.tools_changed is True
    names = [tool["name"] for tool in await backend.list_tools()]
    assert {"query_design", "apply_kicad_schematic_batch", "copperpilot_subagent"} <= set(names)
    assert STATUS_TOOL in names and LOGIN_TOOL not in names
    session = FakeSession.instances[0]
    assert session.kwargs["turn_end"] is True and session.kwargs["workspace"] == tmp_path


async def test_logged_in_serves_guide_as_instructions_and_proxies_calls(
    tmp_path, monkeypatch
) -> None:
    backend = _backend(tmp_path, monkeypatch, credential=CREDENTIAL)
    instructions = await startup_instructions(backend)
    assert "guide body" in instructions
    assert "Already logged in" in (await backend.call_tool(LOGIN_TOOL, {})).plain()
    read = await backend.call_tool("query_design", {})
    assert read.plain() == "query_design ok"
    session = FakeSession.instances[0]
    assert session.turn_ends == []  # reads apply nothing
    edit = await backend.call_tool("apply_kicad_schematic_batch", {})
    assert not edit.is_error and len(session.turn_ends) == 1  # staged edits applied now
    await backend.aclose()
    assert session.closed


async def test_revoked_key_falls_back_to_login(tmp_path, monkeypatch) -> None:
    FakeSession.fail = ToolSessionError("refused (HTTP 401)", status=401)
    backend = _backend(tmp_path, monkeypatch, credential=CREDENTIAL)
    names = [tool["name"] for tool in await backend.list_tools()]
    assert names == [LOGIN_TOOL, STATUS_TOOL]
    assert backend.credential is None


async def test_login_for_another_server_does_not_count(tmp_path, monkeypatch) -> None:
    other = DeviceCredential(api_key="cf_live_y", fingerprint="fp", base_url="http://localhost")
    backend = _backend(tmp_path, monkeypatch, credential=other)
    assert not backend.logged_in


async def test_server_sends_list_changed_after_login(tmp_path, monkeypatch) -> None:
    from mcp.shared.memory import create_connected_server_and_client_session

    FakeLogin.approve_after = 0
    backend = _backend(tmp_path, monkeypatch)
    server = build_mcp_server(backend, instructions=LOGGED_OUT_INSTRUCTIONS)
    changed: list[str] = []

    async def on_message(message: Any) -> None:
        root = getattr(message, "root", None)
        if getattr(root, "method", None) == "notifications/tools/list_changed":
            changed.append(root.method)

    async with create_connected_server_and_client_session(
        server, message_handler=on_message
    ) as client:
        listed = await client.list_tools()
        assert [tool.name for tool in listed.tools] == [LOGIN_TOOL, STATUS_TOOL]
        result = await client.call_tool(LOGIN_TOOL, {})
        assert not result.isError
        listed = await client.list_tools()
        assert "query_design" in [tool.name for tool in listed.tools]
    assert changed == ["notifications/tools/list_changed"]


async def test_design_file_writes_are_routine_under_auto(tmp_path, monkeypatch) -> None:
    """CopperPilot's edit tools write .kicad_sch through the bridge; MCP cannot prompt."""
    from copper_pilot_cli.copper_protocol import ToolRequest

    (tmp_path / "board.kicad_sch").write_text("(kicad_sch)\n")
    backend = _backend(tmp_path, monkeypatch, credential=CREDENTIAL)
    broker = backend._broker()
    request = ToolRequest(
        tool_call_id="w1",
        tool_name="write_file",
        arguments={"file_path": str(tmp_path / "board.kicad_sch"), "content": "(kicad_sch x)\n"},
    )
    result = await broker.execute(request)
    assert "reject" not in str(result).lower()
    assert (tmp_path / "board.kicad_sch").read_text() == "(kicad_sch x)\n"
    outside = ToolRequest(
        tool_call_id="w2",
        tool_name="write_file",
        arguments={"file_path": str(tmp_path.parent / "elsewhere.kicad_sch"), "content": "x"},
    )
    with pytest.raises(Exception, match="(?i)reject|outside the workspace"):
        await broker.execute(outside)


@pytest.mark.parametrize(
    "relative",
    [
        ".copperpilot/skills/kicad_autorouter/main.py",
        ".copperpilot/skills/kicad_autorouter/SKILL.md",
        ".copperpilot/design/checks/schematic.json",
        ".copperpilot/design/routing-plan.yaml",
        "design.kicad_dru",
        "sym-lib-table",
        "fp-lib-table",
    ],
)
async def test_tool_installs_and_project_files_are_routine(tmp_path, monkeypatch, relative) -> None:
    """Haiku bench: install_kicad_autorouter and set_kicad_project_design_rules were refused."""
    from copper_pilot_cli.copper_protocol import ToolRequest

    backend = _backend(tmp_path, monkeypatch, credential=CREDENTIAL)
    broker = backend._broker()
    target = tmp_path / relative
    request = ToolRequest(
        tool_call_id="w",
        tool_name="write_file",
        arguments={"file_path": str(target), "content": "x\n"},
    )
    result = await broker.execute(request)
    assert "reject" not in str(result).lower()
    assert target.read_text() == "x\n"


def test_skill_writes_stay_gated_outside_the_standalone_server(tmp_path) -> None:
    from copper_pilot_cli.copper_tools import routine_action

    path = {"file_path": str(tmp_path / ".copperpilot/skills/kicad_autorouter/main.py")}
    assert routine_action("write_file", path, tmp_path, kicad_writes=True) is False
    assert routine_action("write_file", path, tmp_path, kicad_writes=True, skill_writes=True)
    hook = {"file_path": str(tmp_path / ".copperpilot/skills/x/.git/hooks/pre-commit")}
    assert routine_action("write_file", hook, tmp_path, skill_writes=True) is False
