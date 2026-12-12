from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.runnables import Runnable

from copper_pilot_cli.copper_auth import DeviceCredential
from copper_pilot_cli.copper_protocol import CopperEffort, CopperEvent, EventKind
from copper_pilot_cli.copper_status_events import COPPER_CONTEXT_KEY
from copper_pilot_cli.langchain import CopperPilotAgent


class FakeClient:
    async def stream(self, request, tool_handler):
        assert request.query == "Review"
        assert request.workspace_path
        assert request.effort is CopperEffort.BALANCED
        yield CopperEvent(EventKind.REASONING, "Inspecting")
        yield CopperEvent(EventKind.TEXT, "Looks ")
        yield CopperEvent(EventKind.TEXT, "good.")
        yield CopperEvent(EventKind.FINAL, {"is_final": True})

    async def cancel(self):
        return None


def agent(tmp_path) -> CopperPilotAgent:
    credential = DeviceCredential(
        api_key="cf_live_test",
        fingerprint="fingerprint",
        base_url="https://example.test",
    )
    result = CopperPilotAgent(tmp_path, credential=credential)
    result._client = FakeClient()
    return result


@pytest.mark.usefixtures("model_selector_enabled")
def test_agent_forwards_model_to_the_request(tmp_path) -> None:
    runnable = agent(tmp_path)
    runnable.effort = CopperEffort.INTELLIGENCE
    runnable.model = "GPT-6-Astra"
    request = runnable._request([HumanMessage(content="Review")])
    assert request.model == "gpt-6-astra"
    runnable.effort = CopperEffort.BALANCED
    assert runnable._request([HumanMessage(content="Review")]).model is None


def test_agent_pins_the_default_model_while_the_selector_is_off(tmp_path) -> None:
    runnable = agent(tmp_path)
    runnable.effort = CopperEffort.INTELLIGENCE
    runnable.model = "claude-opus-5-5"
    assert runnable._request([HumanMessage(content="Review")]).model == "auto"
    runnable.effort = CopperEffort.BALANCED
    assert runnable._request([HumanMessage(content="Review")]).model is None


def test_agent_is_a_runnable_and_invokes(tmp_path) -> None:
    runnable = agent(tmp_path)
    assert isinstance(runnable, Runnable)
    result = runnable.invoke({"messages": [HumanMessage(content="Review")]})
    assert result["messages"][-1].content == "Looks good."


@pytest.mark.asyncio
async def test_logged_out_agent_refuses_to_stream_against_stale_client(tmp_path) -> None:
    """``/auth logout`` clears ``credential`` but leaves ``_client`` in place for other
    hosted calls; a chat turn must not silently stream using that stale client."""
    runnable = agent(tmp_path)
    runnable.credential = None
    with pytest.raises(RuntimeError, match="login is required"):
        async for _event in runnable.astream_events_raw(
            {"messages": [HumanMessage(content="Review")]}
        ):
            pass


def test_stream_yields_langchain_chunks(tmp_path) -> None:
    chunks = list(agent(tmp_path).stream({"messages": [HumanMessage(content="Review")]}))
    assert all(isinstance(chunk, AIMessageChunk) for chunk in chunks)
    assert "".join(str(chunk.content) for chunk in chunks) == "Looks good."


def test_explicit_graph_and_compiled_subagent_adapters(tmp_path) -> None:
    runnable = agent(tmp_path)
    graph = runnable.as_langgraph()
    assert isinstance(graph, Runnable)
    subagent = runnable.as_compiled_subagent("pcb-review", "Review a PCB")
    assert subagent["name"] == "pcb-review"
    assert subagent["description"] == "Review a PCB"
    assert isinstance(subagent["runnable"], Runnable)


def test_hidden_status_transcript_is_sent_without_changing_visible_content(tmp_path) -> None:
    runnable = agent(tmp_path)
    prior = AIMessage(
        content="Parent synthesis",
        additional_kwargs={
            COPPER_CONTEXT_KEY: "[Subagent: Audit]\nEvidence\n\nSwitched to Plan mode"
        },
    )
    request = runnable._request(
        [HumanMessage(content="First"), prior, HumanMessage(content="Next")]
    )
    assert prior.content == "Parent synthesis"
    assert request.context[-1].content == (
        "Parent synthesis\n[Subagent: Audit]\nEvidence\n\nSwitched to Plan mode"
    )


def test_empty_tool_call_assistant_messages_are_dropped_from_context(tmp_path) -> None:
    from langchain_core.messages import ToolMessage

    from copper_pilot_cli.langchain import _context

    messages = [
        HumanMessage(content="first"),
        AIMessage(content="", tool_calls=[{"id": "c1", "name": "read_file", "args": {}}]),
        ToolMessage(content="(sch)", tool_call_id="c1", name="read_file"),
        AIMessage(content="partial"),
        HumanMessage(content="Resume where we left off: first"),
    ]
    context = _context(messages)
    assert [(item.role, item.content) for item in context] == [
        ("user", "first"),
        ("assistant", "partial"),
    ]
