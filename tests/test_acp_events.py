"""Structured progress for ACP clients that opted in to ``events``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from acp.helpers import text_block
from test_acp_providers import LocalAgent, connect, local  # noqa: F401 - a fixture
from test_acp_sessions import Hosted, chat, code_of, hosted, say, until  # noqa: F401 - a fixture

from copper_pilot_cli import acp_events
from copper_pilot_cli.agents.runtime import BridgeBroker
from copper_pilot_cli.copper_acp import CopperAcpAgent
from copper_pilot_cli.copper_background import kill_process_tree
from copper_pilot_cli.copper_graph import resume_event, retry_event
from copper_pilot_cli.copper_protocol import CopperEvent, EventKind
from copper_pilot_cli.turn_journal import TurnJournal

PLAN = """---
name: Add a fuse
overview: Protect the input
overall_status: open
todos:
  - id: one
    content: Place F1
    status: open
---

Put a fuse in front of U1.
"""
PLAN_ID = ".copperpilot/plans/fuse.plan.md"


def write_plan(root: Path, text: str = PLAN) -> Path:
    path = root / PLAN_ID
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def events(agent: CopperAcpAgent, kind: str | None = None) -> list[dict[str, Any]]:
    found = [
        item.field_meta["copperpilot"]["event"]
        for item in agent.conn.updates  # ty: ignore[unresolved-attribute]
        if item.session_update == "session_info_update"
    ]
    return [item for item in found if kind is None or item["type"] == kind]


def sent(agent: CopperAcpAgent, kind: str) -> list[Any]:
    return [item for item in agent.conn.updates if item.session_update == kind]  # ty: ignore[unresolved-attribute]


async def started(tmp_path: Path, *features: str) -> tuple[CopperAcpAgent, Any]:
    agent = await connect(*(features or ("events",)))
    session = await agent.new_session(cwd=str(tmp_path))
    return agent, agent.sessions[session.session_id]


def wait(phase: str, **data: Any) -> dict[str, Any]:
    return {"type": "copper.capacity_wait", "title": "Busy", "data": {"phase": phase, **data}}


def note(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": "copper.status_event", "data": {"kind": kind, **data}}


JOURNAL = TurnJournal(query="q", original_len=1)
LINES = [
    (
        {"type": "copper.status", "data": "Reading the board"},
        {"state": "working", "title": "Reading the board"},
    ),
    (
        {"type": "copper.status", "data": "Waiting…", "title": "waiting_for_heartbeat"},
        {"state": "reconnecting", "title": "Waiting…"},
    ),
    (
        wait("queued", retry_in_s=4, attempt=2, model="m"),
        {
            "state": "high_demand",
            "title": "Busy",
            "retryInSeconds": 4,
            "attempt": 2,
            "model": "m",
        },
    ),
    (wait("resumed"), {"state": "recovered", "title": "Busy"}),
    (
        retry_event("scheduled", 2, max_attempts=5, delay_s=1.5),
        {
            "state": "reconnecting",
            "title": "Retrying (1/4) in 1.5s",
            "attempt": 2,
            "maxAttempts": 5,
            "retryInSeconds": 1.5,
        },
    ),
    (
        resume_event(JOURNAL, attempt=1, reason="app_restart", delay_s=0, will_retry=True),
        {
            "state": "resuming",
            "title": "Resuming the turn (app restart)",
            "reason": "app_restart",
            "attempt": 1,
            "retryInSeconds": 0,
        },
    ),
    (
        {"type": "copper.compaction", "data": {"stage": "started"}},
        {"state": "compacting", "title": "Compacting context…"},
    ),
    (
        {"type": "copper.compaction", "data": {"stage": "completed"}, "title": "Done"},
        {"state": "compacted", "title": "Done"},
    ),
    (
        {"type": "copper.compaction", "data": {"stage": "failed"}, "title": "No"},
        {"state": "compaction_failed", "title": "No"},
    ),
    (
        note("model_fallback", to_model="m2", message="Switched to M2."),
        {"state": "model_changed", "model": "m2"},
    ),
    (note("plan_mode_switch"), {"state": "mode_changed", "title": "Switched to Plan mode"}),
]


@pytest.mark.parametrize(("line", "expected"), LINES)
async def test_status_lines_are_events_or_text_but_never_both(
    tmp_path: Path, line: dict[str, Any], expected: dict[str, Any]
) -> None:
    agent, session = await started(tmp_path)
    await agent._emit(session, line)
    (event,) = events(agent, "status")
    assert {**event, **expected} == event
    assert None not in event.values()
    assert len(agent.conn.updates) == 1  # ty: ignore[unresolved-attribute]

    plain, session = await started(tmp_path, "sessions")
    await plain._emit(session, line)
    (update,) = plain.conn.updates  # ty: ignore[unresolved-attribute]
    assert update.session_update in {"agent_thought_chunk", "agent_message_chunk"}


async def test_an_event_changes_nothing_else_about_the_session(tmp_path: Path) -> None:
    update = acp_events.event_update(acp_events.status("working", "x" * 900))
    wire = json.loads(update.model_dump_json(by_alias=True, exclude_none=True))
    assert set(wire) == {"sessionUpdate", "_meta"}, "a null title would clear the chat's title"
    assert len(wire["_meta"]["copperpilot"]["event"]["title"]) == acp_events.MAX_TITLE_CHARS
    del tmp_path


async def test_a_turn_that_stopped_says_it_is_paused(tmp_path: Path) -> None:
    line = resume_event(
        JOURNAL, attempt=3, reason="provider_busy", delay_s=0, will_retry=False, manual_resume=True
    )
    agent, session = await started(tmp_path)
    await agent._emit(session, line)
    (event,) = events(agent)
    assert (event["state"], event["reason"]) == ("paused", "provider_busy")
    assert session.unfinished
    plain, session = await started(tmp_path, "sessions")
    await plain._emit(session, line)
    assert plain.conn.updates == []  # ty: ignore[unresolved-attribute]


async def test_cleared_todos_are_sent(tmp_path: Path) -> None:
    some, none = note("todo_list", items=[{"content": "a", "status": "done"}]), note("todo_list")
    agent, session = await started(tmp_path)
    await agent._emit(session, some)
    await agent._emit(session, none)
    first, second = sent(agent, "plan")
    assert len(first.entries) == 1 and second.entries == []
    assert second.field_meta == {"copperpilot": {"source": "todos"}}
    plain, session = await started(tmp_path, "sessions")
    await plain._emit(session, some)
    await plain._emit(session, none)
    (only,) = sent(plain, "plan")
    assert only.field_meta is None


async def test_background_commands_are_listed_until_they_are_gone(tmp_path: Path) -> None:
    agent, session = await started(tmp_path)
    command = f'"{sys.executable}" -c "import time; print(12345); time.sleep(0.6)"'
    session.broker.foreground_seconds = 0.1
    await session.broker._execute_shell({"command": command, "description": "Wait"})
    await until(lambda: len(events(agent, "background")) == 2)
    session.broker.background.drain()
    await until(lambda: len(events(agent, "background")) == 3)
    running, finished, gone = [item["processes"] for item in events(agent, "background")]
    assert running[0]["status"] == "running" and running[0]["exitCode"] is None
    assert (running[0]["command"], running[0]["description"]) == (command, "Wait")
    assert (finished[0]["id"], finished[0]["status"]) == (running[0]["id"], "completed")
    assert finished[0]["exitCode"] == 0 and gone == []
    assert "output" not in running[0]


async def test_loading_an_open_chat_again_still_reports_its_commands(tmp_path: Path) -> None:
    agent, session = await started(tmp_path)
    await say(agent, session.session_id, "hi")
    command = f'"{sys.executable}" -c "import time; time.sleep(60)"'
    session.broker.foreground_seconds = 0.1
    await session.broker._execute_shell({"command": command, "description": "Wait"})
    await until(lambda: len(events(agent, "background")) == 1)
    await agent.load_session(cwd=str(tmp_path), session_id=session.session_id)
    again = agent.sessions[session.session_id]
    assert again is not session and again.broker.background.has_running()
    await agent.close_session(session.session_id)
    await until(lambda: len(events(agent, "background")) == 2)
    assert events(agent, "background")[-1]["processes"] == []
    assert not session.sending, "the new session tells it"


async def both_run(session: Any) -> list[Any]:
    """A background command of the CopperPilot agent and one of a local agent."""
    bridge = BridgeBroker(lambda: session.broker).current()
    sleep = f'"{sys.executable}" -c "import time; time.sleep(60)"'
    tasks: dict[str, Any] = {}
    for broker in (session.broker, bridge):
        broker.foreground_seconds = 0.1
        await broker._execute_shell({"command": sleep})
        tasks |= broker.background._tasks
    return list(tasks.values())


@pytest.mark.parametrize("commands", [False, True])
async def test_listing_a_local_agents_commands_does_not_end_them_with_the_chat(
    tmp_path: Path, commands: bool
) -> None:
    agent, session = await started(tmp_path, "events", *(["commands"] if commands else []))
    own, agents = await both_run(session)
    await until(lambda: len(events(agent, "background")) == 2)
    shown = {item["id"] for item in events(agent, "background")[-1]["processes"]}
    assert shown == {own.task_id, agents.task_id}
    await agent.close_session(session.session_id)
    assert own.process.returncode is not None
    assert (agents.process.returncode is not None) is commands
    if not commands:
        await until(lambda: not session.sending)
        told = len(events(agent, "background"))
        await kill_process_tree(agents.process)
        await agents.done.wait()
        await asyncio.sleep(0)
        assert len(events(agent, "background")) == told, "the chat is closed"


@pytest.mark.parametrize("features", [("events",), ("commands", "events"), ("sessions",)])
async def test_a_cancel_between_prompts_ends_what_the_client_sees(
    tmp_path: Path, features: tuple[str, ...]
) -> None:
    agent, session = await started(tmp_path, *features)
    tasks = await both_run(session)
    await agent.cancel(session.session_id)
    if "events" in features:
        assert all(task.process.returncode is not None for task in tasks)
        await until(lambda: events(agent, "background")[-1]["processes"] == [])
    else:
        assert all(task.process.returncode is None for task in tasks), "as before"
        for task in tasks:
            await kill_process_tree(task.process)


async def test_a_local_agents_finished_command_is_told_once(tmp_path: Path) -> None:
    agent, session = await started(tmp_path)
    bridge = BridgeBroker(lambda: session.broker).current()
    bridge.foreground_seconds = 0.1
    await bridge._execute_shell(
        {"command": f'"{sys.executable}" -c "import time; time.sleep(0.6)"'}
    )
    await until(lambda: len(events(agent, "background")) == 3)
    listed = [item["processes"] for item in events(agent, "background")]
    assert [[item["status"] for item in step] for step in listed] == [
        ["running"],
        ["completed"],
        [],
    ]


async def test_a_plan_without_todos_clears_those_of_the_last_one(tmp_path: Path) -> None:
    empty = PLAN.replace(
        """todos:
  - id: one
    content: Place F1
    status: open
""",
        "todos: []\n",
    )
    todos = note("todo_list", items=[{"content": "a", "status": "done"}])
    for feature, expected in (("events", [1, 0, 1]), ("sessions", [1, 1])):
        agent, session = await started(tmp_path, feature)
        write_plan(tmp_path)
        await agent._emit_plan_artifact(session, PLAN_ID)
        write_plan(tmp_path, empty)
        await agent._emit_plan_artifact(session, PLAN_ID)
        await agent._emit(session, todos)
        await agent._emit_plan_artifact(session, PLAN_ID)  # leaves the agent's own list
        assert [len(item.entries) for item in sent(agent, "plan")] == expected


@pytest.mark.parametrize("text", ["continue", "/resume"])
async def test_accepting_a_plan_never_resumes(tmp_path: Path, text: str) -> None:
    digest = hashlib.sha256(write_plan(tmp_path).read_bytes()).hexdigest()
    agent = await connect("events")
    session = await chat(agent, tmp_path, "first")
    Hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "the old request"))
    await until(lambda: len(Hosted.requests) == 2)
    await agent.cancel(session)
    await turn
    Hosted.hold = None
    accept = {"copperpilot": {"acceptPlan": {"planId": PLAN_ID, "sha256": digest}}}
    await agent.prompt(session, [text_block(text)], **accept)
    request = Hosted.requests[-1]
    assert request.query == text and not request.resume and request.plan_context is not None


@pytest.mark.parametrize("feature", ["sessions", "events"])
async def test_the_todos_of_a_plan_too_big_to_show_still_arrive(
    tmp_path: Path, feature: str
) -> None:
    write_plan(tmp_path, PLAN + "Long. " * 45_000)
    agent, session = await started(tmp_path, feature)
    await agent._emit_plan_artifact(session, PLAN_ID)
    (todos,) = sent(agent, "plan")
    assert [entry.content for entry in todos.entries] == ["Place F1"]
    assert events(agent, "plan") == [], "it cannot be shown whole, so it cannot be accepted"


async def test_a_plan_is_shown_and_accepted_as_it_was_read(tmp_path: Path) -> None:
    path = write_plan(tmp_path)
    agent, session = await started(tmp_path)
    await agent.set_session_mode(session_id=session.session_id, mode_id="plan")
    await agent._emit_plan_artifact(session, PLAN_ID)
    (event,) = events(agent, "plan")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert event == {
        "type": "plan",
        "planId": PLAN_ID,
        "name": "Add a fuse",
        "overview": "Protect the input",
        "status": "open",
        "sha256": digest,
        "todos": [{"id": "one", "content": "Place F1", "status": "open"}],
        "body": "Put a fuse in front of U1.",
    }
    assert sent(agent, "plan")[0].field_meta == {"copperpilot": {"source": "plan_file"}}

    accept = {"copperpilot": {"acceptPlan": {"planId": PLAN_ID, "sha256": digest}}}
    await agent.prompt(session.session_id, [text_block("")], **accept)
    request = Hosted.requests[-1]
    assert request.query == "Build the attached plan: Add a fuse"
    assert request.mode.value == "agent" and request.plan_context.body == event["body"]
    assert [item.current_mode_id for item in sent(agent, "current_mode_update")] == ["agent"]
    assert path.read_bytes() == PLAN.encode(), "the CLI does not edit the plan"
    await say(agent, session.session_id, "thanks")
    assert Hosted.requests[-1].plan_context is None, "for one turn only"

    path.write_text(PLAN + "And delete U2.\n")
    call = agent.prompt(session.session_id, [text_block("go")], **accept)
    assert (await code_of(call))[1] == "plan_changed"


async def test_a_cancelled_acceptance_leaves_the_mode(tmp_path: Path, monkeypatch: Any) -> None:
    digest = hashlib.sha256(write_plan(tmp_path).read_bytes()).hexdigest()
    agent, session = await started(tmp_path)
    await agent.set_session_mode(session_id=session.session_id, mode_id="plan")

    async def cancelled_meanwhile(*_args: Any) -> None:
        await agent.cancel(session.session_id)

    monkeypatch.setattr(agent, "_announce_commands", cancelled_meanwhile)
    accept = {"copperpilot": {"acceptPlan": {"planId": PLAN_ID, "sha256": digest}}}
    answer = await agent.prompt(session.session_id, [text_block("")], **accept)
    assert answer.stop_reason == "cancelled" and session.mode.value == "plan"
    assert Hosted.requests == []


@pytest.mark.parametrize(
    "wanted",
    [
        "x",
        {"planId": PLAN_ID},
        {"planId": ".copperpilot/plans/gone.plan.md", "sha256": "0"},
        {"planId": "../outside.plan.md", "sha256": "0"},
        {"planId": "a\0.plan.md", "sha256": "0"},
        {"planId": "", "sha256": "0"},
        {"planId": ".copperpilot/plans/broken.plan.md", "sha256": "0"},
        {"planId": ".copperpilot/plans/big.plan.md", "sha256": "0"},
    ],
)
async def test_plans_that_cannot_be_accepted(tmp_path: Path, wanted: Any) -> None:
    plans = write_plan(tmp_path).parent
    (plans / "broken.plan.md").write_text("---\na: [\n---\nx")
    (plans / "big.plan.md").write_text("x" * (acp_events.MAX_PLAN_BYTES + 1))
    agent, session = await started(tmp_path)
    call = agent.prompt(session.session_id, [text_block("go")], copperpilot={"acceptPlan": wanted})
    assert (await code_of(call))[1] == "unknown_plan"
    assert Hosted.requests == []


async def test_handoffs_are_told_live_and_on_load(tmp_path: Path) -> None:
    agent = await connect("events", "providers")
    session = await chat(agent, tmp_path, "first")
    await agent.set_config_option("provider", session, "claude")
    await say(agent, session, "second")
    (live,) = events(agent, "handoff")
    assert live["from"]["provider"] == "copperpilot" and live["to"]["provider"] == "claude"
    assert live["reason"] == "provider_changed" and live["items"] >= 1
    assert set(live) == {"type", "from", "to", "reason", "items", "omitted"}

    agent.conn.updates.clear()  # ty: ignore[unresolved-attribute]
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    replay = agent.conn.updates  # ty: ignore[unresolved-attribute]
    (again,) = events(agent, "handoff")
    assert again == live
    at = next(i for i, item in enumerate(replay) if item.session_update == "session_info_update")
    assert replay[at - 1].content.text == "second", "shown where it happened"


async def test_a_local_agents_plan_is_proposed(tmp_path: Path, monkeypatch: Any) -> None:
    async def planned(self: Any, prompt: str, context: Any) -> Any:
        self.prompts.append(prompt)
        yield CopperEvent(EventKind.STATUS_EVENT, {"kind": "agent_plan", "plan": "# Fuse\n\nAdd."})
        yield CopperEvent(EventKind.FINAL, {"success": True})

    monkeypatch.setattr(LocalAgent, "run_turn", planned)
    agent = await connect("events", "providers")
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    await agent.set_config_option("provider", session, "claude")
    await agent.set_session_mode(session_id=session, mode_id="plan")
    await say(agent, session, "plan it")
    (event,) = events(agent, "plan")
    assert event["name"] == "Fuse" and event["body"].endswith("Add.")
    wanted = {"planId": event["planId"], "sha256": event["sha256"]}
    await agent.prompt(session, [text_block("do it")], copperpilot={"acceptPlan": wanted})
    prompt = LocalAgent.made[-1].prompts[-1]
    assert prompt.startswith("do it") and prompt.endswith(event["body"])
    await asyncio.sleep(0)


def test_a_plan_with_windows_line_endings_has_the_hash_of_the_file(tmp_path: Path) -> None:
    raw = b"---\r\nname: USB-C\r\n---\r\nPlace J1.\r\nRoute it.\r\n"
    file = tmp_path / ".copperpilot/plans/a.plan.md"
    file.parent.mkdir(parents=True)
    file.write_bytes(raw)
    plan, digest = acp_events.read_plan(".copperpilot/plans/a.plan.md", tmp_path)
    assert (plan.name, plan.body) == ("USB-C", "Place J1.\nRoute it.")
    assert digest == hashlib.sha256(raw).hexdigest()
