"""Local agents as ACP providers: options, discovery, kept-alive sessions, handoffs."""

from __future__ import annotations

import asyncio
import functools
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from acp import RequestError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_acp_sessions import (  # noqa: F401 - ``hosted`` is a fixture
    Hosted,
    chat,
    code_of,
    hosted,
    own,
    say,
    until,
)

from copper_pilot_cli import acp_providers, copper_acp
from copper_pilot_cli.acp_providers import ProviderCatalog, ProviderInfo, describe, safety
from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.agents.catalog import CLAUDE_MODELS, AgentModel
from copper_pilot_cli.agents.claude_driver import AgentStatus
from copper_pilot_cli.agents.handoff import build_handoff
from copper_pilot_cli.agents.runtime import AgentSessions
from copper_pilot_cli.agents.session import AgentSession
from copper_pilot_cli.copper_acp import CopperAcpAgent
from copper_pilot_cli.copper_auth import DeviceCredential, save_credential
from copper_pilot_cli.copper_protocol import CopperEvent, EventKind, ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest

_DISCOVER = acp_providers._discover  # the fixtures replace it

GPT = AgentModel(
    id="gpt-x", label="GPT X", efforts=("low", "high"), default_effort="low", is_default=True
)
FOUND = {
    Provider.CLAUDE: ProviderInfo(Provider.CLAUDE, True, "2.1.0", "ok", models=CLAUDE_MODELS),
    Provider.CODEX: ProviderInfo(Provider.CODEX, True, "0.180.0", "required", models=(GPT,)),
    Provider.OPENCODE: ProviderInfo(Provider.OPENCODE, False, unavailable="not installed"),
}


class LocalAgent(AgentSession):
    """Stands in for a live Claude or Codex process."""

    made: list[LocalAgent] = []

    def __init__(self, selection: AgentSelection, **options: Any) -> None:
        super().__init__(selection)
        self.provider, self.options, self.prompts = selection.provider, options, []
        self.hold: asyncio.Event | None = None
        LocalAgent.made.append(self)

    async def start(self) -> None:
        return

    async def run_turn(self, prompt: str, context: Any) -> Any:
        self.prompts.append(prompt)
        yield CopperEvent(EventKind.TEXT, f"{self.provider.value} says hi")
        if self.hold is not None:
            await self.hold.wait()
        yield CopperEvent(EventKind.FINAL, {"success": True})

    async def interrupt(self) -> None:
        return

    async def compact(self) -> str:
        return "Compacted."

    async def aclose(self) -> None:
        self.closed = True


class Tools:
    """Stands in for the CopperPilot tool socket."""

    made: list[dict[str, Any]] = []
    guide, on_progress = "GUIDE", None

    def __init__(self, _credential: Any, **options: Any) -> None:
        Tools.made.append(options)

    async def send_turn_end(self, _turn_id: str) -> None:
        return

    async def aclose(self) -> None:
        return


@pytest.fixture(autouse=True)
def local(monkeypatch: pytest.MonkeyPatch, hosted: type[Hosted]) -> None:  # noqa: F811
    LocalAgent.made, Tools.made = [], []
    fakes = dict.fromkeys(Provider, LocalAgent)
    monkeypatch.setattr(
        copper_acp,
        "AgentSessions",
        functools.partial(AgentSessions, factories=fakes, tool_session_factory=Tools),
    )

    async def discover(provider: Provider, *, strict: bool) -> ProviderInfo:
        del strict
        if provider is Provider.COPPERPILOT:
            return acp_providers._copperpilot()
        return FOUND.get(provider, ProviderInfo(provider, False, unavailable="not installed"))

    monkeypatch.setattr(acp_providers, "_discover", discover)


async def connect(*features: str, approval: ApprovalMode = ApprovalMode.AUTO) -> CopperAcpAgent:
    from acp_fakes import RecordingClient

    agent = CopperAcpAgent(approval=approval)
    agent.on_connect(RecordingClient())  # ty: ignore[invalid-argument-type]
    wanted = dict.fromkeys(features or ("providers", "sessions"), 1)
    await agent.initialize(1, client_capabilities={"_meta": {"copperpilot": wanted}})
    return agent


def shown(response: Any) -> dict[str, str]:
    return {item.id: item.current_value for item in response.config_options}


def values(response: Any, identifier: str) -> list[str]:
    option = next(item for item in response.config_options if item.id == identifier)
    return [item.value for item in option.options]


# -------------------------------------------------------------------- options


async def test_options_follow_the_provider(tmp_path: Path) -> None:
    agent = await connect()
    new = await agent.new_session(cwd=str(tmp_path))
    assert shown(new)["provider"] == "copperpilot"
    assert values(new, "provider") == [item.value for item in Provider]
    assert values(new, "effort") == ["balanced", "intelligence"]

    pick = functools.partial(agent.set_config_option, session_id=new.session_id)
    codex = await pick("provider", value="codex")
    assert shown(codex) == {
        "provider": "codex",
        "mode": "agent",
        "model": "default",
        "effort": "default",
    }
    assert values(codex, "model") == ["default", "gpt-x"]
    assert values(codex, "effort") == ["default", "low", "high"]
    assert shown(await pick("effort", value="high"))["effort"] == "high"

    claude = await pick("provider", value="claude")
    assert shown(claude)["model"] == "default" and shown(claude)["effort"] == "default"
    assert shown(await pick("effort", value="max"))["effort"] == "max"
    plain = await pick("model", value="claude-haiku-4-5")
    assert "effort" not in shown(plain), "this model has no effort levels"


async def test_wrong_choices_are_errors(tmp_path: Path) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    pick = functools.partial(agent.set_config_option, session_id=session)
    for option, value, code in (
        ("provider", "gemini", "unknown_provider"),
        ("provider", "", "unknown_provider"),
        ("provider", "opencode", "provider_unavailable"),
    ):
        assert await code_of(pick(option, value=value)) == (-32602, code)
    await pick("provider", value="codex")
    assert await code_of(pick("model", value="claude-opus-5-5")) == (-32602, "unknown_model")
    assert await code_of(pick("effort", value="max")) == (-32602, "unknown_effort")
    assert agent.sessions[session].selection == AgentSelection(provider=Provider.CODEX)


async def test_without_the_opt_in_nothing_changes(tmp_path: Path) -> None:
    agent = await connect("sessions")
    new = await agent.new_session(cwd=str(tmp_path))
    assert "provider" not in shown(new)
    with pytest.raises(RequestError):
        await agent.set_config_option("provider", new.session_id, "claude")
    await say(agent, new.session_id, "Hi")
    assert LocalAgent.made == [] and len(Hosted.requests) == 1


# ---------------------------------------------------------------------- turns


async def test_an_agent_lives_between_prompts_and_ends_with_the_session(tmp_path: Path) -> None:
    (tmp_path / "b.kicad_sch").write_text("(kicad)")
    agent = await connect()
    named = {"project": {"schematic": "b.kicad_sch"}}
    session = (await agent.new_session(cwd=str(tmp_path), copperpilot=named)).session_id
    await agent.set_config_option("provider", session, "codex")
    await say(agent, session, "one")
    await say(agent, session, "two")
    [codex] = LocalAgent.made
    assert codex.prompts == ["one", "two"], "the second prompt needs no handoff"
    assert Tools.made[0]["files"] == {"schematic": "b.kicad_sch"}
    assert Hosted.requests == []
    [entry] = (await agent.list_sessions()).sessions
    assert own(entry)["provider"] == "codex"
    await agent.close_session(session)
    assert codex.closed


async def test_switching_hands_over_prose_and_marks_it(tmp_path: Path) -> None:
    agent = await connect()
    session = await chat(agent, tmp_path, "Check the regulator")
    await agent.set_config_option("provider", session, "codex")
    await say(agent, session, "Go on")
    await agent.set_config_option("effort", session, "high")
    await say(agent, session, "And now?")
    first, second = LocalAgent.made
    assert first.closed, "one live agent per chat"
    assert "Check the regulator" in first.prompts[0] and first.prompts[0].endswith("Go on")
    assert "codex says hi" in second.prompts[0]
    await agent.set_config_option("provider", session, "copperpilot")
    await say(agent, session, "Your turn")
    assert len(Hosted.requests) == 2

    marks = await handoffs(agent, session, tmp_path)
    assert [item["reason"] for item in marks] == [
        "provider_changed",
        "options_changed",
        "provider_changed",
    ]
    assert marks[0]["from"]["provider"] == "copperpilot" and marks[0]["items"] == 2
    assert marks[1]["to"] == {"provider": "codex", "model": None, "effort": "high"}
    assert marks[2]["to"]["provider"] == "copperpilot" and marks[2]["items"] is None


async def handoffs(agent: CopperAcpAgent, session: str, cwd: Path) -> list[dict[str, Any]]:
    from copper_pilot_cli.copper_graph import create_copper_graph

    made = agent._new_agent(agent.sessions[session], copper_acp.current_credential())  # ty: ignore[invalid-argument-type]
    async with create_copper_graph(made) as runtime:
        state = await runtime.aget_state(runtime.config(session, cwd))
    return state.values["copper_handoffs"]


async def test_the_choice_is_saved_and_a_restart_starts_a_new_agent(tmp_path: Path) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "codex")
    await agent.set_config_option("model", session, "gpt-x")
    await say(agent, session, "one")
    await agent.aclose()
    assert LocalAgent.made[0].closed

    later = await connect()
    loaded = await later.load_session(cwd=str(tmp_path), session_id=session)
    assert shown(loaded)["provider"] == "codex" and shown(loaded)["model"] == "gpt-x"
    await say(later, session, "two")
    assert "codex says hi" in LocalAgent.made[1].prompts[0]
    assert (await handoffs(later, session, tmp_path))[0]["reason"] == "restarted"


async def test_loading_a_live_chat_again_ends_its_agent(tmp_path: Path) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "codex")
    await say(agent, session, "one")
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    assert LocalAgent.made[0].closed


async def test_nothing_changes_during_a_turn(tmp_path: Path) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    Hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "slow"))
    await until(lambda: Hosted.requests)
    for option, value in (("provider", "codex"), ("effort", "balanced"), ("model", "x")):
        refused = await code_of(agent.set_config_option(option, session, value))
        assert refused == (-32600, "session_busy"), option
    await agent.set_config_option("mode", session, "ask")
    Hosted.hold.set()
    await turn


async def test_another_login_never_reaches_a_running_agent(tmp_path: Path) -> None:
    agent = await connect("providers")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "codex")
    await say(agent, session, "one")
    save_credential(DeviceCredential("cf_live_other", "fingerprint", "https://example.test"))
    await say(agent, session, "two")
    first, second = LocalAgent.made
    assert first.closed and not second.closed


async def test_commands_of_a_local_agent(tmp_path: Path) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "codex")
    for text, answer in (
        ("/compact", "has not started"),
        ("/resume", "Only a CopperPilot turn"),
        ("/effort intelligence", "in the chat's options"),
    ):
        await say(agent, session, text)
        assert answer in agent.conn.updates[-1].content.text  # ty: ignore[unresolved-attribute]
    assert LocalAgent.made == []
    await say(agent, session, "hi")
    await say(agent, session, "/compact")
    assert agent.conn.updates[-1].content.text == "Compacted."  # ty: ignore[unresolved-attribute]


async def test_an_unknown_saved_provider_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "codex")
    await say(agent, session, "one")

    def parse(_value: Any) -> Provider:  # as an older CLI without Codex would
        raise acp_providers.UnknownChoice("unknown_provider", "Unknown provider 'codex'.")

    monkeypatch.setattr(copper_acp, "parse_provider", parse)
    loading = agent.load_session(cwd=str(tmp_path), session_id=session)
    assert await code_of(loading) == (-32602, "unknown_provider")


@pytest.mark.parametrize("gone", ["not installed", "it did not answer"])
async def test_a_saved_agent_that_cannot_run_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "codex")
    await say(agent, session, "one")
    await agent.aclose()

    looked = 0

    async def discover(provider: Provider, *, strict: bool) -> ProviderInfo:
        del strict
        nonlocal looked
        looked += 1
        if gone != "not installed":
            raise TimeoutError
        return ProviderInfo(provider, False, unavailable=gone)

    monkeypatch.setattr(acp_providers, "_discover", discover)
    later = await connect()
    loading = later.load_session(cwd=str(tmp_path), session_id=session)
    if gone == "not installed":
        assert await code_of(loading) == (-32602, "provider_unavailable")
        assert session not in later.sessions
        # Installed again: no stale answer keeps the chat closed.
        monkeypatch.setitem(FOUND, Provider.CODEX, ProviderInfo(Provider.CODEX, True, "1", "ok"))
        monkeypatch.setattr(acp_providers, "UNAVAILABLE_SECONDS", 0)

        async def back(provider: Provider, *, strict: bool) -> ProviderInfo:
            del strict
            return FOUND[provider]

        monkeypatch.setattr(acp_providers, "_discover", back)
        loading = later.load_session(cwd=str(tmp_path), session_id=session)
    assert shown(await loading)["provider"] == "codex"
    assert looked == 1, "a slow agent is waited for once"


# ------------------------------------------------------------------ discovery


async def test_the_list_says_what_is_there_and_how_safe_it_is() -> None:
    agent = await connect(approval=ApprovalMode.MANUAL)
    found = (await agent.ext_method("copperpilot/providers/list", {}))["providers"]
    by_id = {item["id"]: item for item in found}
    assert list(by_id) == [item.value for item in Provider]
    assert by_id["codex"]["auth"] == {
        "state": "required",
        "label": "",
        "loginCommand": ["codex", "login"],
    }
    assert by_id["codex"]["models"] == [
        {
            "id": "gpt-x",
            "name": "GPT X",
            "default": True,
            "efforts": ["low", "high"],
            "defaultEffort": "low",
        }
    ]
    assert by_id["opencode"]["unavailableReason"] == "not installed"
    levels = {key: item["safety"]["writes"] for key, item in by_id.items()}
    assert levels == {
        "copperpilot": "asks",
        "claude": "asks",
        "codex": "asks",
        "opencode": "agent_decides",
        "antigravity": "agent_decides",
        "acp": "agent_decides",
    }
    with pytest.raises(RequestError):
        await agent.ext_method("copperpilot/nope", {})


async def test_only_the_agents_the_client_names_are_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def discover(provider: Provider, *, strict: bool) -> ProviderInfo:
        del strict
        started.append(provider.value)
        return ProviderInfo(provider, True, "1", "ok")

    monkeypatch.setattr(acp_providers, "_discover", discover)
    agent = await connect()
    session = await chat(agent, tmp_path)
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    assert started == [], "a CopperPilot chat starts no agent"

    async def ask(**params: Any) -> list[str]:
        found = await agent.ext_method("copperpilot/providers/list", params)
        return [item["id"] for item in found["providers"]]

    assert await ask(providers=["claude", "copperpilot"]) == ["copperpilot", "claude"]
    assert await ask(providers=["claude"], refresh=True) == ["claude"]
    assert await ask(providers=[]) == []
    assert set(started) == {"claude", "copperpilot"}
    for wrong in ("claude", ["claude", "nope"], [["claude"]], [None], {"claude": True}):
        call = agent.ext_method("copperpilot/providers/list", {"providers": wrong})
        assert await code_of(call) == (-32602, "unknown_provider")
    assert set(started) == {"claude", "copperpilot"}


async def test_loading_an_open_chat_again_keeps_its_commands(tmp_path: Path) -> None:
    agent = await connect("providers", "sessions", "commands")
    session = await chat(agent, tmp_path)
    broker = agent.sessions[session].broker
    broker.foreground_seconds = 0.1
    script = tmp_path / "wait.py"
    script.write_text("import time; time.sleep(60)")
    request = ToolRequest(
        tool_call_id="c1",
        tool_name="execute",
        arguments={"command": f'"{sys.executable}" "{script}"'},
    )
    assert (await broker.execute(request))["background"] is True
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    again = agent.sessions[session].broker
    assert again is not broker and again.background.has_running()
    [running] = again.background._tasks.values()
    await agent.close_session(session)
    assert running.process.returncode is not None


@pytest.mark.parametrize("strict", [False, True])
async def test_codex_is_looked_at_the_way_it_will_run(
    monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    """A login of the user's own model provider is of no use to a strict chat."""
    from copper_pilot_cli.agents import codex_driver

    asked: list[bool] = []

    async def status(*, isolated: bool = False) -> AgentStatus:
        asked.append(isolated)
        return AgentStatus(True, True, "ok", "/bin/codex", "99.0.0")

    async def models(*, isolated: bool = False) -> list[Any]:
        asked.append(isolated)
        return []

    monkeypatch.setattr(codex_driver, "codex_status", status)
    monkeypatch.setattr(codex_driver, "list_codex_models", models)
    await _DISCOVER(Provider.CODEX, strict=strict)
    assert asked == [strict, strict]


def test_safety_never_promises_more_than_the_profile_keeps() -> None:
    for provider in Provider:
        relaxed = safety(provider, strict=False)
        assert relaxed["exact"] is False and "asks" not in relaxed.values()


async def test_discovery_is_cached_and_survives_a_broken_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Provider] = []

    async def discover(provider: Provider, *, strict: bool) -> ProviderInfo:
        del strict
        calls.append(provider)
        if provider is Provider.OPENCODE:
            raise OSError("broken")
        return ProviderInfo(provider, True)

    monkeypatch.setattr(acp_providers, "_discover", discover)
    catalog = ProviderCatalog(strict=False)
    await asyncio.gather(*(catalog.get(Provider.CLAUDE) for _ in range(3)))
    assert calls == [Provider.CLAUDE]
    await catalog.get(Provider.CLAUDE, refresh=True)
    assert len(calls) == 2
    found = {item.provider: item for item in await catalog.all()}
    assert found[Provider.OPENCODE].unavailable == "it did not answer; try again"
    assert describe(found[Provider.CLAUDE], strict=False)["installed"] is True


# ------------------------------------------------------------ handoff, safety


def test_a_prose_handoff_leaves_out_tool_data() -> None:
    call = {"id": "c1", "name": "read_file", "args": {"file_path": "SECRET-PATH"}}
    hidden = {"copper_transcript_context": "HIDDEN"}
    messages = [
        HumanMessage("Check U1"),
        AIMessage("U1 is fine", tool_calls=[call], additional_kwargs=hidden),
        ToolMessage("SECRET-OUTPUT", tool_call_id="c1"),
    ]
    made = build_handoff(messages, user_text="go", provider_label="Codex", prose_only=True)
    assert made is not None and "U1 is fine" in made.text and "Tools used: read_file" in made.text
    assert not any(word in made.text for word in ("SECRET", "HIDDEN"))
    full = build_handoff(messages, user_text="go", provider_label="Codex")
    assert full is not None and "SECRET-OUTPUT" in full.text


async def test_an_external_agent_describes_its_own_actions(tmp_path: Path) -> None:
    from copper_pilot_cli.agents.acp_driver import AcpSession as Driver

    asked: list[ApprovalRequest] = []

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request)
        return False

    from copper_pilot_cli.copper_tools import LocalToolBroker

    broker = LocalToolBroker(tmp_path, approve=approve, strict=True)
    driver = Driver.__new__(Driver)
    driver.provider = Provider.OPENCODE
    driver.context = SimpleNamespace(mode=copper_acp.CopperMode.AGENT, broker=broker)  # ty: ignore[invalid-assignment]
    call = {"toolCallId": "t1", "title": "Run tests", "rawInput": {"command": "make"}}
    options = [{"optionId": "a", "kind": "allow_once"}]
    answer = await driver.permission(
        "session/request_permission", {"toolCall": call, "options": options}
    )
    assert answer == {"outcome": {"outcome": "cancelled"}}
    assert asked[0].tool_name == "agent_action" and asked[0].detail is None
    assert asked[0].arguments == {"title": "Run tests", "rawInput": {"command": "make"}}
