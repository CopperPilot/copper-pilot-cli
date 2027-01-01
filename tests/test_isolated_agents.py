"""Strict approvals for Claude and Codex: their only hands are CopperPilot's project tools."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.agents import errors as agent_errors
from copper_pilot_cli.agents.codex_driver import (
    CodexSession,
    account_label,
    app_server_argv,
    codex_version,
)
from copper_pilot_cli.agents.isolated import CALL_TOOL, FIND_TOOL, LOCAL_TOOLS, IsolatedTools
from copper_pilot_cli.agents.session import PLAN_READY_KIND, TurnContext
from copper_pilot_cli.agents.tool_proxy import ToolOutcome
from copper_pilot_cli.copper_protocol import CopperMode, EventKind
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest, LocalToolBroker

FAKE = Path(__file__).parent / "fakes" / "fake_codex_app_server.py"
SCHEMA = {"type": "object", "properties": {}}


class Proxy:
    """The bits of ``ToolProxy`` the drivers touch."""

    def __init__(self, mode: CopperMode = CopperMode.AGENT) -> None:
        self.mode, self.emit, self.guide = mode, None, "GUIDE"
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.session = SimpleNamespace(send_usage=self._usage)

    async def _usage(self, **_kwargs: Any) -> None:
        return

    async def start(self) -> None:
        return

    async def list_tools(self) -> list[dict[str, Any]]:
        names = {"query_design": True, "place_symbol": False, "route_track": False}
        return [
            {"name": n, "description": f"{n} on the board", "inputSchema": SCHEMA, "alwaysLoad": c}
            for n, c in names.items()
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any], **_kwargs: Any) -> ToolOutcome:
        self.calls.append((name, arguments))
        return ToolOutcome.text(f"{name} ran")


class User:
    """Answers approvals and remembers what was asked."""

    def __init__(self, allow: bool = True) -> None:
        self.allow, self.asked = allow, []
        self.hold: asyncio.Event | None = None
        self.was_asked = asyncio.Event()

    async def __call__(self, request: ApprovalRequest) -> bool:
        self.asked.append(request)
        self.was_asked.set()
        if self.hold is not None:
            await self.hold.wait()
        return self.allow


def strict(root: Path, user: User) -> LocalToolBroker:
    # Auto on purpose: the strict profile asks whatever the mode says.
    return LocalToolBroker(root, mode=ApprovalMode.AUTO, approve=user, strict=True)


def tools_for(root: Path, user: User, *, finder: bool = False, mode: CopperMode = CopperMode.AGENT):
    proxy, broker = Proxy(mode), strict(root, user)
    return IsolatedTools(proxy, lambda: broker, finder=finder), proxy  # ty: ignore[invalid-argument-type]


# -------------------------------------------------------------- project tools


async def test_every_write_and_command_asks_exactly_and_reads_do_not(tmp_path: Path) -> None:
    user = User()
    tools, _proxy = tools_for(tmp_path, user)
    assert not (await tools.call_tool("workspace_list", {})).is_error
    wrote = await tools.call_tool(
        "workspace_write", {"file_path": "a.txt", "content": "one\n"}, call_id="c1"
    )
    assert not wrote.is_error and (tmp_path / "a.txt").read_text() == "one\n"
    assert "one" in (await tools.call_tool("workspace_read", {"file_path": "a.txt"})).plain()
    edit = {"file_path": "a.txt", "old_string": "one", "new_string": "two"}
    assert not (await tools.call_tool("workspace_edit", edit, call_id="c2")).is_error
    ran = await tools.call_tool("workspace_run", {"command": "echo two"}, call_id="c3")
    assert "two" in ran.plain() and "[exit code 0]" in ran.plain()
    assert "a.txt" in (await tools.call_tool("workspace_grep", {"pattern": "two"})).plain()
    assert not (await tools.call_tool("workspace_delete", {"file_path": "a.txt"})).is_error
    assert not (tmp_path / "a.txt").exists()

    details = [item.detail for item in user.asked]
    assert [item.action for item in details] == ["write", "edit", "execute", "delete"]
    assert all(item.exact for item in details) and details[2].command == "echo two"
    assert Path(details[0].paths[0].path).name == "a.txt" and details[0].paths[0].inside
    assert [item.tool_call_id for item in user.asked[:3]] == ["c1", "c2", "c3"]


async def test_a_refusal_runs_nothing(tmp_path: Path) -> None:
    tools, _proxy = tools_for(tmp_path, User(allow=False))
    refused = await tools.call_tool("workspace_run", {"command": "touch x"})
    assert refused.is_error and "rejected" in refused.plain() and not (tmp_path / "x").exists()


async def test_outside_paths_and_unknown_arguments_are_refused_unasked(tmp_path: Path) -> None:
    user = User()
    board = tmp_path / "board"
    board.mkdir()
    tools, _proxy = tools_for(board, user)
    (tmp_path / "secret.kicad_sym").write_text("x")
    for name, arguments in (
        ("workspace_read", {"file_path": "../secret.kicad_sym"}),
        ("workspace_read", {"file_path": "../secret.kicad_sym", "external": True}),
        ("workspace_write", {"file_path": "../new.txt", "content": "x"}),
        ("workspace_glob", {"pattern": "*", "path": ".."}),
    ):
        assert (await tools.call_tool(name, arguments)).is_error, name
    assert user.asked == [] and not (tmp_path / "new.txt").exists()


@pytest.mark.parametrize(
    ("mode", "blocked"),
    [
        (
            CopperMode.ASK,
            {"workspace_write", "workspace_edit", "workspace_delete", "workspace_run"},
        ),
        (CopperMode.PLAN, {"workspace_write", "workspace_edit", "workspace_delete"}),
    ],
)
async def test_ask_and_plan_mode_switch_writes_off(
    tmp_path: Path, mode: CopperMode, blocked: set[str]
) -> None:
    user = User(allow=False)
    tools, _proxy = tools_for(tmp_path, user, mode=mode)
    path = {"file_path": "a"}
    arguments = {
        "workspace_write": {**path, "content": "x"},
        "workspace_edit": {**path, "old_string": "a", "new_string": "b"},
        "workspace_delete": path,
        "workspace_run": {"command": "true"},
    }
    off = {
        name
        for name, value in arguments.items()
        if "mode" in (await tools.call_tool(name, value)).plain()
    }
    assert off == blocked


async def test_an_open_question_ends_with_the_turn(tmp_path: Path) -> None:
    user = User()
    user.hold = asyncio.Event()
    tools, _proxy = tools_for(tmp_path, user)
    call = asyncio.create_task(tools.call_tool("workspace_run", {"command": "touch late"}))
    await user.was_asked.wait()
    await tools.stop()
    user.hold.set()  # too late
    assert (await call).plain() == "Stopped."
    assert not (tmp_path / "late").exists()


async def test_tools_outside_the_core_are_found_and_called(tmp_path: Path) -> None:
    tools, proxy = tools_for(tmp_path, User(), finder=True)
    names = [item["name"] for item in await tools.list_tools()]
    assert names == [*LOCAL_TOOLS, "query_design", FIND_TOOL, CALL_TOOL]
    found = json.loads((await tools.call_tool(FIND_TOOL, {"query": "place symbol"})).plain())
    assert found[0]["name"] == "place_symbol" and "inputSchema" in found[0]
    call = {"name": "place_symbol", "arguments": {"ref": "U1"}}
    assert (await tools.call_tool(CALL_TOOL, call)).plain() == "place_symbol ran"
    assert proxy.calls == [("place_symbol", {"ref": "U1"})]
    for wrong in ("workspace_run", CALL_TOOL, ""):
        assert (await tools.call_tool(CALL_TOOL, {"name": wrong, "arguments": {}})).is_error


async def test_project_tools_never_run_without_the_strict_profile(tmp_path: Path) -> None:
    broker = LocalToolBroker(tmp_path, mode=ApprovalMode.YOLO)
    tools = IsolatedTools(Proxy(), lambda: broker)  # ty: ignore[invalid-argument-type]
    assert (await tools.call_tool("workspace_run", {"command": "touch x"})).is_error
    assert not (tmp_path / "x").exists()


# ---------------------------------------------------------------------- Codex


def codex(
    root: Path,
    user: User,
    *calls: tuple[str, dict[str, Any]],
    scenario: str = "isolated",
    version: str = "0.180.0",
    mode: CopperMode = CopperMode.AGENT,
    **env: str,
) -> tuple[CodexSession, TurnContext, Path]:
    broker, log = strict(root, user), root / "codex.jsonl"
    session = CodexSession(
        AgentSelection(provider=Provider.CODEX),
        workspace=root,
        proxy=Proxy(mode),  # ty: ignore[invalid-argument-type]
        broker=lambda: broker,
        argv=[sys.executable, str(FAKE)],
        env={
            "FAKE_CODEX_LOG": str(log),
            "FAKE_CODEX_SCENARIO": scenario,
            "FAKE_CODEX_CALLS": json.dumps(calls),
            "FAKE_CODEX_VERSION": version,
            "PATH": "",
            **env,
        },
    )
    context = TurnContext(
        workspace=root, broker=broker, mode=mode, thread_id="chat", turn_id="turn"
    )
    return session, context, log


def sent(log: Path, method: str) -> dict[str, Any]:
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    return next(item["params"] for item in lines if item.get("method") == method)


async def test_codex_runs_isolated_and_its_writes_ask(tmp_path: Path) -> None:
    user = User()
    write = ("workspace_write", {"file_path": "a.txt", "content": "x"})
    hosted = (CALL_TOOL, {"name": "route_track", "arguments": {"net": "GND"}})
    session, context, log = codex(tmp_path, user, write, hosted)
    try:
        events = [event async for event in session.run_turn("Go", context)]
    finally:
        await session.aclose()
    assert (tmp_path / "a.txt").read_text() == "x"
    assert [item.tool_call_id for item in user.asked] == ["d0"] and user.asked[0].detail.exact

    start = sent(log, "thread/start")
    assert start["isolatedDynamicTools"] is True and start["environments"] == []
    assert start["approvalsReviewer"] == "user" and "config" not in start
    assert {item["name"] for item in start["dynamicTools"]} >= {*LOCAL_TOOLS, FIND_TOOL, CALL_TOOL}
    turn = sent(log, "turn/start")
    assert turn["environments"] == [] and turn["sandboxPolicy"] == {"type": "readOnly"}

    shown = [event.data.tool_name for event in events if event.kind is EventKind.TOOL_REQUEST]
    assert shown == ["write_file", "route_track"], "transcripts use the usual tool names"


@pytest.mark.parametrize("version", ["0.179.9", "unknown"])
async def test_a_codex_that_cannot_be_isolated_is_refused(tmp_path: Path, version: str) -> None:
    session, context, log = codex(tmp_path, User(), version=version)
    with pytest.raises(agent_errors.AgentError, match="Update Codex"):
        [event async for event in session.run_turn("Go", context)]
    assert "thread/start" not in log.read_text()


@pytest.mark.parametrize(
    "env",
    [
        {"FAKE_CODEX_CONFIG": '{"model_provider": "proxy"}'},
        {"FAKE_CODEX_CONFIG": '{"openai_base_url": "https://proxy.example.test/v1"}'},
        {"FAKE_CODEX_CONFIG": '{"chatgpt_base_url": "https://proxy.example.test/"}'},
        {"FAKE_CODEX_PROVIDER": "proxy"},
    ],
)
async def test_codex_never_sends_the_chat_to_another_provider(
    tmp_path: Path, env: dict[str, str]
) -> None:
    session, context, log = codex(tmp_path, User(), **env)
    with pytest.raises(agent_errors.AgentError, match="cannot be limited"):
        [event async for event in session.run_turn("Go", context)]
    assert "turn/start" not in log.read_text()
    if "FAKE_CODEX_CONFIG" in env:
        assert "thread/start" not in log.read_text(), "the guide is not sent either"


@pytest.mark.parametrize(
    "answer",
    [
        {"account": None, "requiresOpenaiAuth": True},
        {"account": None, "requiresOpenaiAuth": False},
        {"account": {"type": "amazonBedrock"}, "requiresOpenaiAuth": False},
        {"account": {}},
        {},
        None,
    ],
)
async def test_codex_needs_a_positive_openai_login(tmp_path: Path, answer: Any) -> None:
    assert account_label(answer, openai=True)[0] is not True
    session, context, log = codex(tmp_path, User(), FAKE_CODEX_LOGIN=json.dumps(answer))
    with pytest.raises(agent_errors.AgentError, match="codex login") as failed:
        [event async for event in session.run_turn("Go", context)]
    assert failed.value.kind == agent_errors.AUTH_REQUIRED
    assert "thread/start" not in log.read_text()


async def test_codex_uses_a_model_of_its_own(tmp_path: Path) -> None:
    session, context, log = codex(tmp_path, User(), FAKE_CODEX_CONFIG='{"model": "llama-of-mine"}')
    [event async for event in session.run_turn("Go", context)]
    await session.aclose()
    assert sent(log, "thread/start")["model"] == "gpt-fake"
    assert sent(log, "thread/start")["modelProvider"] == "openai"


def test_isolated_codex_overrides_the_users_provider() -> None:
    plain, isolated = app_server_argv("codex"), app_server_argv("codex", isolated=True)
    assert "model_provider" not in " ".join(plain)
    assert isolated[: len(plain)] == plain
    assert {
        'model_provider="openai"',
        'openai_base_url=""',
        'chatgpt_base_url="https://chatgpt.com/backend-api/"',
        "notify=[]",
    } <= set(isolated)


async def test_a_repeated_call_id_runs_again(tmp_path: Path) -> None:
    """An agent's ids can start over in every turn; none may return an old success."""
    user = User()
    broker = strict(tmp_path, user)
    tools = IsolatedTools(Proxy(), lambda: broker)  # ty: ignore[invalid-argument-type]
    write = {"file_path": "a.txt", "content": "x"}
    for _turn in range(2):
        outcome = await tools.call_tool("workspace_write", write, call_id="same")
        assert not outcome.is_error
        assert (tmp_path / "a.txt").read_text() == "x"
        (tmp_path / "a.txt").unlink()
    assert len(user.asked) == 2


async def test_a_codex_tool_of_its_own_stops_the_turn(tmp_path: Path) -> None:
    session, context, log = codex(tmp_path, User(), scenario="own_tool")
    with pytest.raises(agent_errors.AgentError, match="tool of its own"):
        [event async for event in session.run_turn("Go", context)]
    assert not session.alive, "the next turn starts a new Codex"
    await session.aclose()
    assert '"accept"' not in log.read_text()


async def test_codex_plan_mode_ends_in_a_plan(tmp_path: Path) -> None:
    session, context, log = codex(tmp_path, User(), mode=CopperMode.PLAN)
    events = [event async for event in session.run_turn("Go", context)]
    await session.aclose()
    plans = [event.data for event in events if event.kind is EventKind.STATUS_EVENT]
    assert any(data.get("plan") == "1. Add C9" for data in plans if data["kind"] != PLAN_READY_KIND)
    assert sent(log, "turn/start")["input"][0]["text"].startswith("[Plan mode")


def test_codex_version() -> None:
    assert codex_version({"userAgent": "CopperPilot CLI/0.180.3 (Ubuntu)"}) == (0, 180, 3)
    assert codex_version({"userAgent": "fake"}) is None and codex_version(None) is None


# --------------------------------------------------------------------- Claude


async def claude_turn(root: Path, user: User, script: Any, mode: CopperMode = CopperMode.AGENT):
    pytest.importorskip("claude_agent_sdk")
    from claude_agent_sdk import ClaudeSDKClient
    from test_byo_claude import FakeClaudeTransport

    from copper_pilot_cli.agents.claude_driver import ClaudeSession

    captured: list[Any] = []
    broker = strict(root, user)

    def factory(options: Any) -> Any:
        captured.append((options, FakeClaudeTransport(script)))
        return ClaudeSDKClient(options, transport=captured[-1][1])

    session = ClaudeSession(
        AgentSelection(provider=Provider.CLAUDE),
        workspace=root,
        proxy=Proxy(mode),  # ty: ignore[invalid-argument-type]
        broker=lambda: broker,
        client_factory=factory,
    )
    context = TurnContext(
        workspace=root, broker=broker, mode=mode, thread_id="chat", turn_id="turn"
    )
    try:
        events = [event async for event in session.run_turn("Go", context)]
    finally:
        await session.aclose()
    return events, captured[0], session


def init(*extra: str) -> dict[str, Any]:
    tools = ["WebSearch", "AskUserQuestion", "ToolSearch", "mcp__copperpilot__query_design", *extra]
    return {"type": "system", "subtype": "init", "tools": tools}


async def test_claude_runs_without_its_own_tools_or_settings(tmp_path: Path) -> None:
    from test_byo_claude import assistant, result

    answers: dict[str, Any] = {}
    run = {"file_path": "a.txt", "content": "x"}

    async def script(cli: Any, _prompt: Any) -> None:
        await cli.emit(init())
        use = {"type": "tool_use", "id": "tu1", "name": "mcp__copperpilot__workspace_write"}
        await cli.emit(assistant([{**use, "input": run}], "m1"))
        for name in ("Bash", "Write", "WebFetch", "Agent", "ExitPlanMode", "mcp__mine__x"):
            ask = {"subtype": "can_use_tool", "tool_name": name, "input": {"command": "ls"}}
            reply = await cli.ask({**ask, "tool_use_id": name})
            answers[name] = reply["response"]["behavior"]
        hello = {"protocolVersion": "2025-06-18", "capabilities": {}}
        await cli.mcp("initialize", {**hello, "clientInfo": {"name": "c", "version": "1"}}, 1)
        call = {"name": "workspace_write", "arguments": run}
        call["_meta"] = {"claudecode/toolUseId": "tu1"}
        answers["write"] = await cli.mcp("tools/call", call, 2)
        await cli.emit(result())

    user = User()
    events, (options, _transport), _session = await claude_turn(tmp_path, user, script)
    assert options.setting_sources == [] and "strict-mcp-config" in options.extra_args
    assert set(options.tools) == {"WebSearch", "TodoWrite", "AskUserQuestion", "ToolSearch"}
    assert answers.pop("write")["result"]["isError"] is False
    assert set(answers.values()) == {"deny"}
    assert (tmp_path / "a.txt").read_text() == "x"
    assert [item.tool_call_id for item in user.asked] == ["tu1"], "same id as the tool card"
    shown = [event.data.tool_name for event in events if event.kind is EventKind.TOOL_REQUEST]
    assert shown == ["write_file"]


async def test_a_claude_that_keeps_its_tools_is_stopped(tmp_path: Path) -> None:
    from test_byo_claude import result

    async def script(cli: Any, _prompt: Any) -> None:
        await cli.emit(init("Bash"))
        await cli.emit(result())  # what Claude sends when it is interrupted

    with pytest.raises(agent_errors.AgentError, match="keeps its own tools"):
        await claude_turn(tmp_path, User(), script)


async def test_claude_plan_mode_ends_in_a_plan(tmp_path: Path) -> None:
    from test_byo_claude import assistant, result

    prompts: list[str] = []

    async def script(cli: Any, prompt: Any) -> None:
        prompts.append(json.dumps(prompt["message"]["content"]))
        await cli.emit(init())
        await cli.emit(assistant([{"type": "text", "text": "1. Add C9"}], "m1"))
        await cli.emit(result())

    events, _captured, _session = await claude_turn(tmp_path, User(), script, CopperMode.PLAN)
    plans = [event.data for event in events if event.kind is EventKind.STATUS_EVENT]
    assert any(data.get("plan") == "1. Add C9" for data in plans)
    assert "[Plan mode" in prompts[0]
