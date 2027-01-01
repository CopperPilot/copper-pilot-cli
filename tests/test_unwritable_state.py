"""Nobody needs the files that were added for clients that opt in to something.

A lock, a remembered account or a marker that cannot be made, changed or removed must not
stop anybody who signs in, asks or chats as before. Each of these files is replaced by
something that no program can write to, also as root and on Windows, and then everything an
existing user does is run.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from test_acp_sessions import Hosted, chat, connect, hosted, ids, say  # noqa: F401 - a fixture
from test_auth_json import Service, service  # noqa: F401 - a fixture

from copper_pilot_cli import copper_app, copper_auth, copper_config, copper_main, sessions
from copper_pilot_cli.copper_auth import load_credential
from copper_pilot_cli.copper_config import paths
from copper_pilot_cli.copper_graph import create_copper_graph
from copper_pilot_cli.langchain import CopperPilotAgent


def _folder(path: Path) -> None:
    """In place of a file: cannot be opened, replaced or deleted."""
    path.mkdir(parents=True)
    (path / "keep").touch()


def _file(path: Path) -> None:
    """In place of a folder: nothing can be made in it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


BROKEN: dict[str, Callable[[], tuple[Callable[[Path], None], Path]]] = {
    "login lock": lambda: (_folder, paths().state / ".auth.json.lock"),
    "account": lambda: (_folder, paths().state / "account.json"),
    "recent projects lock": lambda: (_folder, paths().state / ".recent-projects.json.lock"),
    "chat locks": lambda: (_file, sessions.get_db_path().parent / "in-use"),
    "one chat's lock": lambda: (_folder, sessions.get_db_path().parent / "in-use" / "x.lock"),
}


def _cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["copper-pilot", *args])
    with pytest.raises(SystemExit) as stopped:
        copper_main.cli_main()
    return int(stopped.value.code or 0)


async def _terminal(root: Path) -> list[str]:
    """Two turns of the real terminal app; the chat's messages afterwards."""
    agent = CopperPilotAgent(root, conversation_id="terminal")
    async with create_copper_graph(agent) as runtime:
        app = copper_app.CopperPilotApp(runtime, agent.tool_broker, root, "terminal")
        async with app.run_test(size=(100, 40)):
            for text in ("first", "second"):
                await app._submit(text)
                assert app._turn_task is not None
                await app._turn_task
        state = await runtime.aget_state(runtime.config("terminal", root))
    return [str(message.content) for message in state.values["messages"]]


async def _editor(root: Path) -> None:
    agent = await connect(opt_in=False)
    session = await chat(agent, root)
    assert (await say(agent, session, "again")).stop_reason == "end_turn"
    await agent.load_session(cwd=str(root), session_id=session)
    assert session in await ids(agent)


@pytest.mark.parametrize("what", [*BROKEN, "nothing"])
def test_everything_works_without(
    tmp_path: Path,
    service: Service,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    what: str,
) -> None:
    async def no_notice() -> None:
        return None

    monkeypatch.setattr(copper_app, "check_for_background_notice", no_notice)
    monkeypatch.setattr(copper_main, "notify_background_update", no_notice)
    monkeypatch.setattr(copper_auth, "open_url_quietly", lambda _url: True)
    monkeypatch.setattr(copper_config, "_STATE_LOCK_SECONDS", 0.1)
    monkeypatch.setenv("COPPER_PILOT_CLI_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sessions, "_db_path", None)
    if what == "one chat's lock":
        lock = BROKEN[what]()[1]
        monkeypatch.setattr(sessions, "_lease_path", lambda _thread: lock)
    if what in BROKEN:
        make, path = BROKEN[what]()
        make(path)
    board = tmp_path / "board"
    board.mkdir()

    service.approve()
    assert _cli(monkeypatch, "auth", "login") == 0
    assert load_credential() is not None
    capsys.readouterr()
    ask = ("-n", "--json", "--mode", "ask", "-m", "review")
    assert _cli(monkeypatch, str(board), *ask) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["type"] == "final" and "text" in [event["type"] for event in events]
    assert asyncio.run(_terminal(board)) == ["first", "Done.", "second", "Done."]
    asyncio.run(_editor(board))
    assert len(Hosted.requests) == 5
    assert _cli(monkeypatch, "auth", "logout") == 0
    assert load_credential() is None
    if what in BROKEN:
        assert path.exists(), "it stayed unusable all the time"
