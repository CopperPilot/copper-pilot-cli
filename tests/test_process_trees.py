"""Nothing a chat started is left when the chat, stdin or the whole process ends."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from acp_fakes import CREDENTIAL, RecordingClient

from copper_pilot_cli import copper_acp
from copper_pilot_cli.agents.jsonrpc import JsonRpcProcess
from copper_pilot_cli.agents.runtime import BridgeBroker
from copper_pilot_cli.copper_acp import CopperAcpAgent
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode
from copper_pilot_cli.process_trees import ProcessTrees

OPT_IN = {"_meta": {"copperpilot": {"commands": 1}}}
posix_only = pytest.mark.skipif(os.name == "nt", reason="uses a POSIX shell")

# Writes its number to a file, then waits for a minute.
_WAITER = "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(60)"


def waiter(mark: Path) -> str:
    """A shell command that runs ``_WAITER``."""
    script = mark.parent / "waiter.py"
    script.write_text(_WAITER, encoding="utf-8")
    return f'"{sys.executable}" "{script}" "{mark}"'


def written(mark: Path) -> int:
    return int(mark.read_text() or 0) if mark.exists() else 0


async def started(mark: Path) -> int:
    async with asyncio.timeout(20):
        while not written(mark):  # noqa: ASYNC110 - another process writes it
            await asyncio.sleep(0.02)
    return written(mark)


def running(pid: int) -> bool:
    if sys.platform == "win32":
        listed = subprocess.run(  # noqa: S603 - a system tool
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in listed.stdout
    with contextlib.suppress(OSError):
        # A process that ended but was not waited for is not running.
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    listed = subprocess.run(  # noqa: S603 - a system tool
        ["ps", "-o", "stat=", "-p", str(pid)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(listed.stdout.strip()) and not listed.stdout.strip().startswith("Z")


async def ends(pid: int) -> None:
    async with asyncio.timeout(15):
        while running(pid):  # noqa: ASYNC110 - not our child
            await asyncio.sleep(0.05)


@pytest.fixture(params=["opted in", "strict"])
async def session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Any:
    monkeypatch.setattr(copper_acp, "load_credential", lambda: CREDENTIAL)
    strict = request.param == "strict"
    agent = CopperAcpAgent(approval=ApprovalMode.MANUAL if strict else ApprovalMode.AUTO)
    agent.on_connect(RecordingClient())  # type: ignore[arg-type]
    if not strict:
        await agent.initialize(1, client_capabilities=OPT_IN)
    made = await agent.new_session(cwd=str(tmp_path))
    found = agent.sessions[made.session_id]
    found.broker.foreground_seconds = 0.3

    async def yes(_request: Any) -> bool:
        return True

    found.broker.approve = yes
    yield agent, found
    await agent.aclose()


def command(text: str, call_id: str = "c") -> ToolRequest:
    return ToolRequest(tool_call_id=call_id, tool_name="execute", arguments={"command": text})


@pytest.mark.parametrize("through_bridge", [False, True])
@pytest.mark.parametrize("how", ["close", "eof"])
async def test_background_commands_end_with_the_chat(
    tmp_path: Path, session: Any, how: str, through_bridge: bool
) -> None:
    agent, chat = session
    broker = BridgeBroker(lambda: chat.broker).current() if through_bridge else chat.broker
    broker.foreground_seconds = 0.3
    result = await broker.execute(command(waiter(tmp_path / "pid")))
    assert result["background"] is True
    assert chat.broker.background.has_running(), "a tool of the local agent counts too"
    pid = await started(tmp_path / "pid")
    await (agent.close_session(chat.session_id) if how == "close" else agent.aclose())
    await ends(pid)
    assert agent.sessions == {}


@posix_only
@pytest.mark.parametrize("through_bridge", [False, True])
async def test_what_a_finished_command_left_running_ends_too(
    tmp_path: Path, session: Any, through_bridge: bool
) -> None:
    agent, chat = session
    broker = BridgeBroker(lambda: chat.broker).current() if through_bridge else chat.broker
    broker.foreground_seconds = 10
    result = await broker.execute(command(f"{waiter(tmp_path / 'pid')} >/dev/null 2>&1 &"))
    assert result["exit_code"] == 0
    pid = await started(tmp_path / "pid")
    assert running(pid), "it may go on while the chat is open"
    await agent.close_session(chat.session_id)
    await ends(pid)


@posix_only
async def test_cancel_ends_a_command_that_only_waits_for_what_it_left(
    tmp_path: Path, session: Any
) -> None:
    _agent, chat = session
    chat.broker.foreground_seconds = 30
    # The shell is done at once, but its child still holds the output open.
    turn = asyncio.create_task(chat.broker.execute(command(f"{waiter(tmp_path / 'pid')} &")))
    pid = await started(tmp_path / "pid")
    await asyncio.sleep(0.2)
    await chat.broker.cancel_all()
    with pytest.raises(asyncio.CancelledError):
        await turn
    await ends(pid)


_AUTO = """
import asyncio, os, sys
from pathlib import Path
from acp_fakes import RecordingClient
from copper_pilot_cli import copper_acp
from copper_pilot_cli.agents.runtime import BridgeBroker
from copper_pilot_cli.copper_protocol import ToolRequest

how, opt_in, *commands = sys.argv[1:]

async def serve(agent, **_options):
    agent.on_connect(RecordingClient())
    wanted = {"_meta": {"copperpilot": {"commands": 1}}} if opt_in == "yes" else None
    await agent.initialize(1, client_capabilities=wanted)
    session = agent._register("t", Path.cwd())
    bridge = BridgeBroker(lambda: session.broker).current()
    for n, command in enumerate(commands):
        broker = bridge if n % 2 else session.broker
        broker.foreground_seconds = 0.5
        await broker.execute(
            ToolRequest(tool_call_id=str(n), tool_name="execute", arguments={"command": command})
        )
    def begun():
        return sum(1 for item in Path().iterdir() if not item.suffix and item.read_text())
    while begun() < len(commands):  # before the numbers are there nobody can look for them
        await asyncio.sleep(0.02)
    if how == "cancel":
        session.turn = asyncio.create_task(asyncio.sleep(30))
    if how in ("cancel", "idle cancel"):
        await agent.cancel("t")
    if how == "close":
        await agent.close_session("t")
    print("ready", flush=True)
    await asyncio.to_thread(sys.stdin.read)

copper_acp.run_agent = serve
copper_acp.run_acp()
"""


@posix_only
@pytest.mark.parametrize("opt_in", [False, True])
async def test_in_auto_commands_go_on_unless_the_client_opts_in(
    tmp_path: Path, opt_in: bool
) -> None:
    ways = ("eof", "killed", "cancel", "idle cancel", "close")
    for how in ways:
        (tmp_path / how).mkdir()
    await asyncio.gather(*(_auto_commands(tmp_path / how, how, opt_in) for how in ways))


async def _auto_commands(tmp_path: Path, how: str, opt_in: bool) -> None:
    """Jobs of the chat and (every second one) of a local agent, and which are ended."""
    names = ("background", "bridge background", "left", "bridge left")
    marks = [tmp_path / name.replace(" ", "-") for name in names]
    commands = [waiter(mark) for mark in marks[:2]]
    commands += [f"{waiter(mark)} </dev/null >/dev/null 2>&1 &" for mark in marks[2:]]
    owner = await asyncio.create_subprocess_exec(
        *(sys.executable, "-c", _AUTO, how, "yes" if opt_in else "no", *commands),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent)},
    )
    assert owner.stdin is not None and owner.stdout is not None
    assert (await asyncio.wait_for(owner.stdout.readline(), 30)).strip() == b"ready"
    pids = dict(zip(names, [await started(mark) for mark in marks], strict=True))
    try:
        if how == "eof":
            owner.stdin.close()
            await asyncio.wait_for(owner.wait(), 20)
        elif how == "killed":
            owner.kill()
            await owner.wait()
        if how == "cancel":  # Stop: a command that was left running goes on either way
            gone = {"background", "bridge background"} if opt_in else {"background"}
        elif how == "idle cancel":
            gone = {"background", "bridge background"} if opt_in else set()
        elif how == "close":
            gone = set(names) if opt_in else {"background"}
        else:
            gone = set(names) if opt_in else set()
        for name in gone:
            await ends(pids[name])
        await asyncio.sleep(0.5)
        assert {name for name, pid in pids.items() if not running(pid)} == gone
    finally:
        for pid in pids.values():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        if owner.returncode is None:
            owner.kill()
            await owner.wait()


@posix_only
async def test_a_command_is_over_when_its_first_process_is(tmp_path: Path, session: Any) -> None:
    """Its number may be given away while something it left still holds the output open."""
    _agent, chat = session
    # Answered only when the output closes if the shell is done before anybody waits for it.
    turn = asyncio.create_task(chat.broker.execute(command(f"{waiter(tmp_path / 'pid')} &")))
    pid = await started(tmp_path / "pid")
    [tree] = chat.broker.background.trees._trees.values()
    async with asyncio.timeout(5):
        while not tree._reported:  # noqa: ASYNC110 - polled by the code under test
            await asyncio.sleep(0.05)
    assert running(pid) and tree.alive()
    await chat.broker.cancel_all()
    await asyncio.gather(turn, return_exceptions=True)


_OWNER = """
import asyncio, sys
from copper_pilot_cli.agents.jsonrpc import JsonRpcProcess
from copper_pilot_cli.copper_background import BackgroundProcessManager, run_shell
from copper_pilot_cli.process_trees import ProcessTrees
from pathlib import Path

async def main():
    trees = ProcessTrees()
    manager = BackgroundProcessManager(trees)
    for command in sys.argv[1:-2]:
        await run_shell(command, Path.cwd(), manager=manager, foreground_seconds=0.3)
    agent = JsonRpcProcess([sys.executable, *sys.argv[-2:]], trees=trees)
    await agent.start()
    print("ready", flush=True)
    await asyncio.sleep(60)

asyncio.run(main())
"""


async def test_everything_ends_when_the_process_is_killed(tmp_path: Path) -> None:
    marks = [tmp_path / name for name in ("background", "left", "agent")]
    commands = [waiter(marks[0])]
    if os.name != "nt":
        commands.append(f"{waiter(marks[1])} >/dev/null 2>&1 &")
    else:
        marks.pop(1)
    owner = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _OWNER,
        *commands,
        str(tmp_path / "waiter.py"),
        str(marks[-1]),
        stdout=asyncio.subprocess.PIPE,
    )
    assert owner.stdout is not None
    assert (await asyncio.wait_for(owner.stdout.readline(), 30)).strip() == b"ready"
    pids = [await started(mark) for mark in marks]
    assert all(running(pid) for pid in pids)
    owner.kill()
    await owner.wait()
    for pid in pids:
        await ends(pid)


@posix_only
def test_a_number_that_was_given_to_somebody_else_is_left_alone() -> None:
    """After a command and all it started are gone, its number may name another program."""
    trees = ProcessTrees()
    other = subprocess.Popen(["sleep", "60"], start_new_session=True)  # noqa: S603, S607
    try:
        # Ours has ended; this is a later program of that number.
        trees.add(other.pid, lambda: True)
        trees.kill_all()
        assert other.poll() is None
    finally:
        os.killpg(other.pid, signal.SIGKILL)
        other.wait()


async def test_closing_a_local_agent_ends_what_it_started(tmp_path: Path) -> None:
    mark = tmp_path / "pid"
    waiter(mark)
    # An agent that starts a program and ends politely when its stdin closes.
    agent = (
        "import subprocess,sys; subprocess.Popen([sys.executable,*sys.argv[1:]],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
        "stderr=subprocess.DEVNULL); sys.stdin.read()"
    )
    script = str(tmp_path / "waiter.py")
    rpc = JsonRpcProcess([sys.executable, "-c", agent, script, str(mark)], trees=ProcessTrees())
    await rpc.start()
    pid = await started(mark)
    await rpc.aclose()
    await ends(pid)


async def test_a_real_acp_process_exits_when_stdin_closes(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "copper_pilot_cli",
        "acp",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert process.stdin is not None and process.stdout is not None
    frame = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}
    process.stdin.write(json.dumps(frame).encode() + b"\n")
    await asyncio.wait_for(process.stdout.readline(), 30)
    began = time.monotonic()
    process.stdin.close()
    assert await asyncio.wait_for(process.wait(), 20) == 0
    assert time.monotonic() - began < 15


@posix_only
@pytest.mark.parametrize("how", ["close", "killed"])
async def test_commands_an_agent_started_in_a_session_of_their_own_end_too(
    tmp_path: Path, how: str
) -> None:
    """Claude Code gives every shell its own session, so no group of ours holds it."""
    mark = tmp_path / "pid"
    waiter(mark)
    agent = (
        "import subprocess,sys; subprocess.Popen([sys.executable,*sys.argv[1:]],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
        "stderr=subprocess.DEVNULL,start_new_session=True);"
        "sys.stdin.read()"
    )
    if how == "close":
        trees = ProcessTrees()
        rpc = JsonRpcProcess(
            [sys.executable, "-c", agent, str(tmp_path / "waiter.py"), str(mark)], trees=trees
        )
        await rpc.start()
        pid = await started(mark)
        other = ProcessTrees()
        other.environment()
        other.kill_all()
        assert running(pid), "another chat was closed"
        await rpc.aclose()
        trees.kill_all()
    else:
        owner = await asyncio.create_subprocess_exec(
            *(
                sys.executable,
                "-c",
                _OWNER.replace("*sys.argv[-2:]", f"'-c', {agent!r}, *sys.argv[-2:]"),
            ),
            *(str(tmp_path / "waiter.py"), str(mark)),
        )
        pid = await started(mark)
        owner.kill()
        await owner.wait()
    await ends(pid)
