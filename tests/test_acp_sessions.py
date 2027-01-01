"""ACP session management on a real ``sessions.db``, with a scripted hosted service."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from acp import RequestError
from acp.schema import TextContentBlock
from acp_fakes import CREDENTIAL, RecordingClient
from langchain_core.messages import HumanMessage

from copper_pilot_cli import acp_sessions, copper_acp, copper_config, sessions
from copper_pilot_cli.copper_account import account_id, remember_account
from copper_pilot_cli.copper_acp import CopperAcpAgent
from copper_pilot_cli.copper_auth import save_credential
from copper_pilot_cli.copper_config import paths
from copper_pilot_cli.copper_protocol import ChatRequest, CopperEvent, EventKind
from copper_pilot_cli.copper_workspace import discover_workspace
from copper_pilot_cli.turn_journal import JournalStore, TurnJournal

ME, YOU = "me@example.test", "you@example.test"
OPT_IN = {"_meta": {"copperpilot": {"sessions": 1}}}


class Hosted:
    """Stands in for the hosted chat socket."""

    requests: list[ChatRequest] = []
    hold: asyncio.Event | None = None

    def __init__(self, *_args: Any) -> None:
        return

    async def stream(self, request: ChatRequest, _execute: Any) -> AsyncIterator[CopperEvent]:
        Hosted.requests.append(request)
        yield CopperEvent(EventKind.TEXT, "Done.")
        if Hosted.hold is not None:
            await Hosted.hold.wait()
        yield CopperEvent(EventKind.FINAL, {"success": True})

    async def cancel(self) -> None:
        return


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> type[Hosted]:
    Hosted.requests, Hosted.hold = [], None
    monkeypatch.setattr("copper_pilot_cli.langchain.HostedChatClient", Hosted)
    monkeypatch.setattr(sessions, "_db_path", None)  # cached for the life of a process
    save_credential(CREDENTIAL)
    sign_in(monkeypatch, ME)
    return Hosted


def sign_in(monkeypatch: pytest.MonkeyPatch, email: str | None) -> None:
    async def limits(_credential: Any, *, request_timeout: float = 15) -> dict[str, Any]:
        if email is None:
            raise OSError("offline")
        return {"user_email": email}

    monkeypatch.setattr(copper_acp, "token_limits", limits)
    if email is not None:
        remember_account(CREDENTIAL, {"user_email": email})
    else:
        (paths().state / "account.json").unlink(missing_ok=True)


async def connect(*, opt_in: bool = True) -> CopperAcpAgent:
    agent = CopperAcpAgent()
    agent.on_connect(RecordingClient())  # ty: ignore[invalid-argument-type]
    await agent.initialize(1, client_capabilities=OPT_IN if opt_in else None)
    return agent


def board(root: Path, *names: str) -> Path:
    for name in names:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("(kicad)")
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


async def chat(agent: CopperAcpAgent, cwd: Path, text: str = "Review it", **meta: Any) -> str:
    session = await agent.new_session(cwd=str(cwd), **meta)
    await say(agent, session.session_id, text)
    return session.session_id


async def say(agent: CopperAcpAgent, session_id: str, text: str) -> Any:
    return await agent.prompt(session_id, [TextContentBlock(type="text", text=text)])


def own(response: Any) -> dict[str, Any]:
    return response.field_meta["copperpilot"]


async def code_of(call: Any) -> tuple[int, str | None]:
    with pytest.raises(RequestError) as failed:
        await call
    return failed.value.code, (failed.value.data or {}).get("code")


async def ids(agent: CopperAcpAgent, **kwargs: Any) -> list[str]:
    return [item.session_id for item in (await agent.list_sessions(**kwargs)).sessions]


# -------------------------------------------------------------------- listing


async def test_list_is_newest_first_with_titles_and_a_folder_filter(tmp_path: Path) -> None:
    agent = await connect()
    assert await ids(agent) == []
    a, b = board(tmp_path / "a", "a.kicad_pro"), board(tmp_path / "b")
    first = await chat(agent, a, "\n  Check the power tree\nand more")
    second = await chat(agent, b, "x" * 300)
    await agent.new_session(cwd=str(a))  # never prompted: leaves nothing behind
    assert await ids(agent) == [second, first]
    await say(agent, first, "again")
    listing = await agent.list_sessions()
    assert [item.session_id for item in listing.sessions] == [first, second]
    entry = listing.sessions[0]
    assert entry.title == "Check the power tree" and entry.cwd == str(a)
    assert len(listing.sessions[1].title) == acp_sessions.TITLE_CHARS
    assert entry.updated_at >= entry.field_meta["copperpilot"]["createdAt"]
    assert abs(time.time() - _seconds(entry.updated_at)) < 60
    assert own(entry)["owner"] == "verified" and own(entry)["loaded"] is True
    assert await ids(agent, cwd=str(a)) == [first]
    assert await ids(agent, cwd=str(tmp_path / "gone")) == []


def _seconds(stamp: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


async def test_list_pages_do_not_repeat_or_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await connect()
    monkeypatch.setattr(acp_sessions, "PAGE_SIZE", 2)
    mine: list[str] = []
    for index in range(7):
        sign_in(monkeypatch, YOU if index in {1, 4, 5} else ME)
        created = await chat(await connect(), tmp_path, f"chat {index}")
        if index not in {1, 4, 5}:
            mine.insert(0, created)
    sign_in(monkeypatch, ME)
    seen: list[str] = []
    cursor = None
    for _page in range(10):
        page = await agent.list_sessions(cursor=cursor)
        assert len(page.sessions) <= 2
        seen += [item.session_id for item in page.sessions]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == mine
    assert (await code_of(agent.list_sessions(cursor="nonsense")))[0] == -32602


# ------------------------------------------------------------------- ownership


async def test_chats_of_another_account_are_hidden_and_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await connect()
    session = await chat(agent, tmp_path)
    sign_in(monkeypatch, YOU)
    # The session that is still open belongs to the first account.
    assert await code_of(say(agent, session, "hi")) == (-32602, "not_owner")
    agent = await connect()
    assert await ids(agent) == []
    load = {"cwd": str(tmp_path), "session_id": session}
    assert await code_of(agent.load_session(**load)) == (-32602, "not_owner")
    assert await code_of(agent.delete_session(session)) == (-32602, "not_owner")
    # Nobody can be asked who is signed in: not the same as "yours".
    sign_in(monkeypatch, None)
    assert await code_of(agent.delete_session(session)) == (-32602, "account_unknown")
    sign_in(monkeypatch, ME)
    other = board(tmp_path / "other")
    assert await code_of(agent.load_session(cwd=str(other), session_id=session)) == (
        -32602,
        "wrong_cwd",
    )
    loaded = own(await agent.load_session(**load))
    assert loaded["owner"] == "verified"
    assert loaded["accountId"] == account_id(CREDENTIAL.base_url, ME)


async def test_chats_from_an_older_cli_have_no_known_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(monkeypatch, None)
    session = await chat(await connect(opt_in=False), tmp_path)
    sign_in(monkeypatch, YOU)
    agent = await connect()
    assert own((await agent.list_sessions()).sessions[0])["owner"] == "unknown"
    loaded = await agent.load_session(cwd=str(tmp_path), session_id=session)
    assert own(loaded)["owner"] == "unknown"


async def test_without_the_opt_in_loading_is_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await chat(await connect(), tmp_path)
    sign_in(monkeypatch, YOU)
    agent = await connect(opt_in=False)
    assert (await agent.new_session(cwd=str(tmp_path))).field_meta is None
    loaded = await agent.load_session(cwd=str(board(tmp_path / "x")), session_id=session)
    assert loaded is not None and loaded.field_meta is None


async def test_a_session_opened_offline_is_not_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hosted: type[Hosted]
) -> None:
    sign_in(monkeypatch, None)
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    # No turn without an owner: the chat could not be told apart afterwards.
    assert await code_of(say(agent, session, "hi")) == (-32602, "account_unknown")
    assert hosted.requests == [] and await ids(agent) == []
    # Somebody else signs in.
    save_credential(replace(CREDENTIAL, api_key="cf_live_other"))
    sign_in(monkeypatch, YOU)
    assert await code_of(say(agent, session, "hi")) == (-32602, "not_owner")
    # Online again with the login it was opened with: it belongs to that account now.
    save_credential(CREDENTIAL)
    sign_in(monkeypatch, ME)
    await say(agent, session, "hi")
    assert own((await agent.list_sessions()).sessions[0])["owner"] == "verified"
    sign_in(monkeypatch, YOU)
    assert await code_of(say(agent, session, "hi")) == (-32602, "not_owner")


@pytest.mark.parametrize("opt_in", [True, False])
async def test_a_chat_continued_by_another_account_is_not_used_from_an_old_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hosted: type[Hosted], opt_in: bool
) -> None:
    """Two windows have the chat open; the account changes and the other one goes on."""
    sign_in(monkeypatch, None)
    session = await chat(await connect(opt_in=False), tmp_path, "nobody's yet")
    sign_in(monkeypatch, ME)
    mine = await connect()
    await mine.load_session(cwd=str(tmp_path), session_id=session)
    if not opt_in:  # a client that does not ask about owners takes over any chat
        await say(mine, session, "mine")
    theirs = await connect(opt_in=opt_in)
    other = replace(CREDENTIAL, api_key="cf_live_other")
    save_credential(other)
    remember_account(other, {"user_email": YOU})
    await theirs.load_session(cwd=str(tmp_path), session_id=session)
    await say(theirs, session, "private of the other account")
    save_credential(CREDENTIAL)
    sign_in(monkeypatch, ME)
    sent = len(hosted.requests)
    assert await ids(mine) == []
    assert await code_of(say(mine, session, "I am back")) == (-32602, "not_owner")
    assert await code_of(mine.load_session(cwd=str(tmp_path), session_id=session)) == (
        -32602,
        "not_owner",
    )
    assert len(hosted.requests) == sent
    assert "private of the other account" not in str(mine.conn.updates)  # ty: ignore
    # The account that has it now goes on as before.
    save_credential(other)
    remember_account(other, {"user_email": YOU})
    assert (await say(theirs, session, "next")).stop_reason == "end_turn"


async def test_a_chat_is_held_while_it_is_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody can take the chat over between the check of its owner and the replay."""
    agent = await connect()
    session = await chat(agent, tmp_path)
    original = copper_acp.create_copper_graph
    seen: list[bool] = []

    def graph(*args: Any, **kwargs: Any) -> Any:
        seen.append(sessions.chat_in_use(session))
        return original(*args, **kwargs)

    monkeypatch.setattr(copper_acp, "create_copper_graph", graph)
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    assert seen == [True] and not sessions.chat_in_use(session)
    # Clients without the opt-in load as before, also next to a running turn.
    await (await connect(opt_in=False)).load_session(cwd=str(tmp_path), session_id=session)
    assert seen == [True, False]


async def test_a_chat_that_moved_is_listed_under_its_new_folder(tmp_path: Path) -> None:
    old, new = board(tmp_path / "old"), board(tmp_path / "new")
    plain = await connect(opt_in=False)
    session = await chat(plain, old)
    await plain.load_session(cwd=str(new), session_id=session)
    await say(plain, session, "here now")
    agent = await connect()
    assert await ids(agent, cwd=str(new)) == [session]
    assert await ids(agent, cwd=str(old)) == []


# ------------------------------------------------------------- delete and close


async def test_delete_removes_the_chat_and_its_unfinished_turn(tmp_path: Path) -> None:
    agent = await connect()
    session = await chat(agent, tmp_path)
    JournalStore().save(TurnJournal(query="q", original_len=1, thread_id=session))
    assert own(await agent.delete_session(session)) == {"deleted": True}
    assert await ids(agent) == [] and session not in agent.sessions
    assert JournalStore().load(session) is None
    assert own(await agent.delete_session(session)) == {"deleted": False}


async def test_a_running_turn_blocks_delete_and_load_but_not_close(
    tmp_path: Path, hosted: type[Hosted]
) -> None:
    agent = await connect()
    session = await chat(agent, tmp_path)
    hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "long one"))
    await until(lambda: len(hosted.requests) == 2)
    assert await code_of(agent.delete_session(session)) == (-32600, "session_busy")
    load = agent.load_session(cwd=str(tmp_path), session_id=session)
    assert await code_of(load) == (-32600, "session_busy")
    listed = own((await agent.list_sessions()).sessions[0])
    assert listed["busy"] is True and listed["unfinishedTurn"] is None
    await agent.close_session(session)
    assert (await turn).stop_reason == "cancelled"
    assert session not in agent.sessions
    assert await ids(agent) == [session], "closing keeps the saved chat"
    with pytest.raises(RequestError):
        await agent.close_session(session)


async def test_two_prompts_at_once_start_one_turn(tmp_path: Path, hosted: type[Hosted]) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    answers = await asyncio.gather(
        say(agent, session, "one"), say(agent, session, "two"), return_exceptions=True
    )
    assert len(hosted.requests) == 1
    refused = [item for item in answers if isinstance(item, RequestError)]
    assert [item.data["code"] for item in refused] == ["session_busy"]
    assert agent.sessions[session].busy is False
    await say(agent, session, "three")
    assert len(hosted.requests) == 2


async def test_cancel_while_a_prompt_is_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hosted: type[Hosted]
) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    real = agent._announce_commands

    async def cancelled_meanwhile(*args: Any) -> None:
        await real(*args)
        await agent.cancel(session)

    monkeypatch.setattr(agent, "_announce_commands", cancelled_meanwhile)
    assert (await say(agent, session, "hi")).stop_reason == "cancelled"
    assert hosted.requests == []


_HOLD = """
import asyncio, sys
from copper_pilot_cli.sessions import chat_lease
async def main():
    async with chat_lease(sys.argv[1]):
        print("held", flush=True)
        await asyncio.to_thread(sys.stdin.read)
asyncio.run(main())
"""


@pytest.mark.parametrize("end", ["normal", "killed"])
async def test_another_process_cannot_touch_a_running_chat(
    tmp_path: Path, hosted: type[Hosted], end: str
) -> None:
    agent = await connect()
    session = await chat(agent, tmp_path)
    other = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _HOLD,
        session,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert other.stdin is not None and other.stdout is not None
    assert (await asyncio.wait_for(other.stdout.readline(), 30)).strip() == b"held"
    load = {"cwd": str(tmp_path), "session_id": session}
    for call in (
        agent.delete_session(session),
        say(agent, session, "hi"),
        agent.load_session(**load),
    ):
        assert await code_of(call) == (-32600, "session_busy")
    assert own((await agent.list_sessions()).sessions[0])["busy"] is True
    # A client that knows nothing about this can look at the chat, but one of two turns
    # that go on from the same saved chat would be lost, so it cannot start one.
    older = await connect(opt_in=False)
    await older.load_session(**load)
    assert await code_of(say(older, session, "hi")) == (-32600, "session_busy")
    assert await code_of(say(older, session, "/compact")) == (-32600, "session_busy")
    assert (await say(older, session, "/effort")).stop_reason == "end_turn"
    if end == "killed":
        other.kill()
    else:
        other.stdin.close()
    await other.wait()
    await say(older, session, "hi")
    await agent.load_session(**load)
    await say(agent, session, "hi")
    assert len(hosted.requests) == 3
    assert own(await agent.delete_session(session)) == {"deleted": True}


# A turn of the terminal app or ``ask``: both run through this runtime.
_TERMINAL = """
import asyncio, sys
from pathlib import Path
from langchain_core.messages import HumanMessage
from copper_pilot_cli import langchain
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.copper_protocol import CopperEvent, EventKind
from copper_pilot_cli.sessions import ChatBusyError

class Hosted:
    def __init__(self, *_args): pass
    async def stream(self, _request, _execute):
        print("running", flush=True)
        await asyncio.to_thread(sys.stdin.readline)
        yield CopperEvent(EventKind.TEXT, "terminal answer")
        yield CopperEvent(EventKind.FINAL, {"success": True})
    async def cancel(self): pass

langchain.HostedChatClient = Hosted

async def main():
    root = Path(sys.argv[1])
    agent = langchain.CopperPilotAgent(root, conversation_id=sys.argv[2])
    async with create_copper_graph(agent) as runtime:
        config = runtime.config(sys.argv[2], root)
        values = {"messages": [HumanMessage(content="terminal question")]}
        try:
            async for _ in runtime.astream(values, config):
                pass
        except ChatBusyError as exc:
            print("refused", exc, flush=True)
            return
        print("done", flush=True)

asyncio.run(main())
"""


@pytest.mark.parametrize("first", ["editor", "terminal"])
@pytest.mark.parametrize("opt_in", [True, False])
async def test_a_terminal_and_an_editor_do_not_lose_each_others_turns(
    tmp_path: Path, hosted: type[Hosted], first: str, opt_in: bool
) -> None:
    agent = await connect(opt_in=opt_in)
    session = await chat(agent, tmp_path, "start")
    hosted.hold = asyncio.Event()
    turn: asyncio.Task[Any] | None = None
    if first == "editor":
        turn = asyncio.create_task(say(agent, session, "editor question"))
        await until(lambda: len(hosted.requests) == 2)
    terminal = await asyncio.create_subprocess_exec(
        *(sys.executable, "-c", _TERMINAL, str(tmp_path), session),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert terminal.stdin is not None and terminal.stdout is not None
    try:
        line = (await asyncio.wait_for(terminal.stdout.readline(), 30)).decode()
        if turn is not None:
            assert line.startswith("refused This chat is answering in another")
            hosted.hold.set()
            await turn
        else:
            assert line.strip() == "running"
            refused = await code_of(say(agent, session, "editor question"))
            assert refused == (-32600, "session_busy")
            terminal.stdin.write(b"\n")
            assert (await terminal.stdout.readline()).strip() == b"done"
        await asyncio.wait_for(terminal.wait(), 30)
    finally:
        if terminal.returncode is None:
            terminal.kill()
            await terminal.wait()
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    shown = str(agent.conn.updates)  # ty: ignore[unresolved-attribute]
    assert f"{first} question" in shown


async def test_a_chat_is_let_go_when_its_reader_goes_away(tmp_path: Path) -> None:
    agent = await connect(opt_in=False)
    session = await chat(agent, tmp_path)
    runner = agent._new_agent(agent.sessions[session], CREDENTIAL)
    values = {"messages": [HumanMessage(content="hi")]}
    async with copper_acp.create_copper_graph(runner) as runtime:
        stream = runtime.astream(values, runtime.config(session, tmp_path))
        await anext(stream)
        assert sessions.chat_in_use(session)
    assert not sessions.chat_in_use(session)
    await stream.aclose()


@pytest.mark.parametrize("fault", [errno.ENOLCK, errno.EACCES, errno.ENOSPC])
@pytest.mark.parametrize("opt_in", [True, False])
async def test_a_chat_works_without_lock_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: int, opt_in: bool
) -> None:
    def no_lock(_path: Path) -> None:
        raise OSError(fault, "no lock here")

    monkeypatch.setattr(copper_config, "_try_lock", no_lock)
    agent = await connect(opt_in=opt_in)
    session = await chat(agent, tmp_path)
    await say(agent, session, "again")
    await agent.load_session(cwd=str(tmp_path), session_id=session)
    assert await ids(agent) == [session]


# ------------------------------------------------------------------ identity


async def test_a_chat_is_saved_with_its_account_when_the_account_file_cannot_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(monkeypatch, None)
    (paths().state / "account.json").mkdir()

    def answer(email: str | None) -> None:
        async def limits(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {} if email is None else {"user_email": email}

        monkeypatch.setattr(copper_acp, "token_limits", limits)

    answer(ME)
    mine = await connect()
    session = await chat(mine, tmp_path, "my secret board")
    assert own((await mine.list_sessions()).sessions[0])["owner"] == "verified"
    answer(YOU)
    save_credential(replace(CREDENTIAL, api_key=CREDENTIAL.api_key + "2"))
    yours = await connect()
    assert await ids(yours) == []
    load = yours.load_session(cwd=str(tmp_path), session_id=session)
    assert (await code_of(load))[1] == "not_owner"
    # CopperPilot answers, but does not say who this is.
    answer(None)
    opened = (await yours.new_session(cwd=str(tmp_path))).session_id
    assert (await code_of(say(yours, opened, "hi")))[1] == "account_unknown"
    assert len(Hosted.requests) == 1


async def test_a_turn_holds_the_chat_for_other_processes(
    tmp_path: Path, hosted: type[Hosted]
) -> None:
    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "long one"))
    await until(lambda: len(hosted.requests) == 1)
    probe = "import sys; from copper_pilot_cli.sessions import chat_in_use as used; "
    probe += "sys.exit(7 if used(sys.argv[1]) else 0)"

    async def seen_from_outside() -> int:
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", probe, session)
        return await child.wait()

    assert await seen_from_outside() == 7
    hosted.hold.set()
    await turn
    assert await seen_from_outside() == 0


async def until(ready: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not ready():  # noqa: ASYNC110 - the fakes have no event for this
            await asyncio.sleep(0.01)


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX shell")
async def test_close_stops_background_commands(tmp_path: Path) -> None:
    from copper_pilot_cli.copper_protocol import ToolRequest

    agent = await connect()
    session = (await agent.new_session(cwd=str(tmp_path))).session_id
    broker = agent.sessions[session].broker
    broker.foreground_seconds = 0.1
    await broker.execute(
        ToolRequest(tool_call_id="c", tool_name="execute", arguments={"command": "sleep 30"})
    )
    assert broker.background.has_running()
    await agent.close_session(session)
    assert not broker.background.has_running()


# ------------------------------------------------------------ unfinished turns


async def test_unfinished_turns_are_reported_by_list_and_load(
    tmp_path: Path, hosted: type[Hosted]
) -> None:
    agent = await connect()
    session = await chat(agent, tmp_path, "first")
    load = {"cwd": str(tmp_path), "session_id": session}
    assert own(await agent.load_session(**load))["unfinishedTurn"] is None
    hosted.hold = asyncio.Event()
    turn = asyncio.create_task(say(agent, session, "second"))
    await until(lambda: len(hosted.requests) == 2)
    await agent.cancel(session)
    assert (await turn).stop_reason == "cancelled"
    listed = own((await agent.list_sessions()).sessions[0])["unfinishedTurn"]
    assert listed["resumeWith"] == "/resume" and listed["errorType"] == "aborted"
    assert listed["rootTurnId"] and listed["startedAt"].endswith("Z")
    assert own(await agent.load_session(**load))["unfinishedTurn"] == listed
    hosted.hold = None
    await say(agent, session, "/resume")
    assert hosted.requests[-1].resume["root_turn_id"] == listed["rootTurnId"]
    assert own((await agent.list_sessions()).sessions[0])["unfinishedTurn"] is None


# --------------------------------------------------------------- project files


async def test_named_files_reach_the_service_and_are_remembered(
    tmp_path: Path, hosted: type[Hosted]
) -> None:
    root = board(
        tmp_path, "a.kicad_pro", "a.kicad_sch", "a.kicad_pcb", "sub/b.kicad_sch", "sub/b.kicad_pcb"
    )
    agent = await connect()
    plain = own(await agent.new_session(cwd=str(root)))
    assert plain["project"]["schematic"] == "a.kicad_sch"
    named = {"project": {"schematic": str(root / "sub/b.kicad_sch")}}
    session = await chat(agent, root, copperpilot=named)
    assert hosted.requests[-1].schematic_path == "sub/b.kicad_sch"
    assert hosted.requests[-1].pcb_path == "a.kicad_pcb", "what is not named is discovered"
    load = {"cwd": str(root), "session_id": session}
    assert own(await agent.load_session(**load))["project"]["schematic"] == "sub/b.kicad_sch"
    changed = {"project": {"pcb": "sub/b.kicad_pcb"}}
    assert own(await agent.load_session(**load, copperpilot=changed))["project"] == {
        "project": "a.kicad_pro",
        "schematic": "sub/b.kicad_sch",
        "pcb": "sub/b.kicad_pcb",
    }
    (root / "sub/b.kicad_sch").unlink()
    gone = own(await agent.load_session(**load))["project"]
    assert gone["schematic"] == "a.kicad_sch", "a saved file that is gone is discovered again"


@pytest.mark.parametrize(
    "project",
    [
        {"schematic": "missing.kicad_sch"},
        {"schematic": "../outside.kicad_sch"},
        {"schematic": "link.kicad_sch"},
        {"schematic": "a.kicad_pcb"},
        {"schematic": ""},
        {"schematic": 3},
        {"schematic": "a\0.kicad_sch"},
        {"gerber": "a.kicad_pcb"},
        "a.kicad_pro",
    ],
)
async def test_bad_project_files_are_refused(tmp_path: Path, project: Any) -> None:
    root = board(tmp_path / "in", "a.kicad_pcb")
    outside = board(tmp_path, "outside.kicad_sch") / "outside.kicad_sch"
    try:
        (root / "link.kicad_sch").symlink_to(outside)
    except OSError:
        pytest.skip("no symbolic links here")
    call = (await connect()).new_session(cwd=str(root), copperpilot={"project": project})
    assert await code_of(call) == (-32602, "invalid_project_path")


def test_a_named_project_brings_its_own_files(tmp_path: Path) -> None:
    root = board(tmp_path, "a.kicad_pro", "a.kicad_sch", "sub/b.kicad_pro", "sub/b.kicad_sch")
    context = discover_workspace(root, project="sub/b.kicad_pro")
    assert context.project_files == ("sub/b.kicad_pro", "a.kicad_pro")
    assert context.schematic_path == "sub/b.kicad_sch"


# ------------------------------------------------------------------- the wire


async def test_a_real_process_lists_closes_and_deletes(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "copper_pilot_cli",
        "acp",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "COPPER_PILOT_API_URL": "http://127.0.0.1:9"},
    )
    assert process.stdin is not None and process.stdout is not None
    sent = 0

    async def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal sent
        sent += 1
        frame = {"jsonrpc": "2.0", "id": sent, "method": method, "params": params}
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        while True:
            answer = json.loads(await asyncio.wait_for(process.stdout.readline(), 30))
            if answer.get("id") == sent:
                return answer

    ready = await call("initialize", {"protocolVersion": 1, "clientCapabilities": OPT_IN})
    capabilities = ready["result"]["agentCapabilities"]
    assert set(capabilities["sessionCapabilities"]) >= {"list", "close", "delete"}
    assert capabilities["_meta"]["copperpilot"]["sessions"] == {"version": 1}
    new = await call("session/new", {"cwd": str(tmp_path), "mcpServers": []})
    session = new["result"]["sessionId"]
    assert new["result"]["_meta"]["copperpilot"]["owner"] == "verified"
    assert (await call("session/list", {}))["result"]["sessions"] == []
    assert "error" not in await call("session/close", {"sessionId": session})
    deleted = await call("session/delete", {"sessionId": session})
    assert deleted["result"]["_meta"]["copperpilot"] == {"deleted": False}
    unknown = await call("session/fork", {"sessionId": session, "cwd": str(tmp_path)})
    assert unknown["error"]["code"] == -32601
    process.stdin.close()
    assert await asyncio.wait_for(process.wait(), 20) == 0


def test_delete_is_not_advertised_when_the_sdk_cannot_route_it() -> None:
    assert copper_acp.route_session_delete(SimpleNamespace(), object()) is False
