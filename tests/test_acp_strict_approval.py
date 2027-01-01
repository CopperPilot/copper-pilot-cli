"""``copper-pilot acp --approval manual``: the client decides on every action."""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest
from acp_fakes import CREDENTIAL, RecordingClient, cancelled

from copper_pilot_cli import approval_detail, copper_acp, deepagents_tools
from copper_pilot_cli.agents import AgentSelection, Provider
from copper_pilot_cli.agents.runtime import BridgeBroker, save_agent_plan, set_plan_status
from copper_pilot_cli.agents.tool_proxy import ToolProxy
from copper_pilot_cli.approval_detail import MAX_COMMAND_BYTES, NotShowable, describe_action
from copper_pilot_cli.copper_acp import CopperAcpAgent
from copper_pilot_cli.copper_main import cli_main, command_parser
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import (
    ApprovalMode,
    ApprovalRequest,
    LocalToolBroker,
    ToolRejected,
)

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs symbolic links or a POSIX shell")


@pytest.fixture
def board(tmp_path: Path) -> Path:
    root = tmp_path / "board"
    root.mkdir()
    (root / "main.kicad_sch").write_text("(kicad_sch R1)", encoding="utf-8")
    return root.resolve()


@pytest.fixture
def strict(board: Path, monkeypatch: pytest.MonkeyPatch):
    """(client, broker) of a strict ACP session on ``board``."""
    monkeypatch.setattr(copper_acp, "load_credential", lambda: CREDENTIAL)

    async def make(
        answer: Any = "allow", provider: str = "copperpilot"
    ) -> tuple[RecordingClient, LocalToolBroker]:
        agent = CopperAcpAgent(approval=ApprovalMode.MANUAL)
        client = RecordingClient(answer)
        agent.on_connect(client)  # type: ignore[arg-type]
        session = await agent.new_session(cwd=str(board))
        opened = agent.sessions[session.session_id]
        opened.selection = AgentSelection(provider=Provider(provider))
        return client, opened.broker

    return make


def call(tool: str, call_id: str = "call-1", **arguments: Any) -> ToolRequest:
    return ToolRequest(tool_call_id=call_id, tool_name=tool, arguments=arguments)


async def test_initialize_advertises_the_profile() -> None:
    def approval(response: Any) -> dict[str, Any]:
        meta = response.agent_capabilities.field_meta["copperpilot"]
        assert meta["contract"] == 1
        return meta["approval"]

    strict_profile = approval(await CopperAcpAgent(approval=ApprovalMode.MANUAL).initialize(1))
    assert strict_profile["version"] == 1
    assert strict_profile["profile"] == "manual"
    assert strict_profile["sessionGrants"] is False
    assert strict_profile["timeoutSeconds"] < 600  # the hosted service's own wait
    default = approval(await CopperAcpAgent().initialize(1))
    assert (default["profile"], default["sessionGrants"]) == ("auto", True)


def test_flag_selects_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    assert command_parser("acp").parse_args([]).approval == "auto"
    with pytest.raises(SystemExit):
        command_parser("acp").parse_args(["--approval", "yolo"])
    modes: list[ApprovalMode] = []
    monkeypatch.setattr(sys, "argv", ["copper-pilot", "acp", "--approval", "manual"])
    monkeypatch.setattr("copper_pilot_cli.copper_main.load_acp_runner", lambda: modes.append)
    monkeypatch.setattr("copper_pilot_cli.copper_main.configure_diagnostics", lambda: None)
    cli_main()
    assert modes == [ApprovalMode.MANUAL]


async def test_every_write_and_command_asks_once_each(strict, board: Path) -> None:
    client, broker = await strict()
    # Auto would run all of these without asking.
    await broker.execute(call("write", "a", file_path="notes.md", content="hi"))
    await broker.execute(call("edit", "b", file_path="notes.md", old_string="hi", new_string="bye"))
    await broker.execute(call("bash", "c", command="git status"))
    await broker.execute(call("bash", "d", command="git status"))
    await broker.execute(call("write_binary_file", "e", file_path="x.png", data="aGk="))
    await broker.execute(call("delete_file", "f", file_path="x.png"))
    assert [item["permission"]["action"] for item in client.permissions] == [
        "write",
        "edit",
        "execute",
        "execute",
        "write",
        "delete",
    ]
    assert len({item["permission"]["requestId"] for item in client.permissions}) == 6
    for item in client.permissions:
        assert [(o.option_id, o.kind) for o in item["options"]] == [
            ("allow", "allow_once"),
            ("reject", "reject_once"),
        ]
    assert (board / "notes.md").read_text(encoding="utf-8") == "bye"
    assert not (board / "x.png").exists()


async def test_reads_inside_the_project_do_not_ask(strict) -> None:
    client, broker = await strict("reject")
    result = await broker.execute(call("read", file_path="main.kicad_sch"))
    assert "R1" in str(result["result"])
    await broker.execute(call("ls", "l", path="."))
    await broker.execute(call("grep", "g", pattern="R1"))
    assert client.permissions == []


async def test_permission_names_canonical_paths_and_state(strict, board: Path) -> None:
    client, broker = await strict("reject")
    raw = "sub/../main.kicad_sch"
    with pytest.raises(ToolRejected):
        await broker.execute(call("edit", file_path=raw, old_string="R1", new_string="x" * 5_000))
    request = client.permissions[0]
    permission = request["permission"]
    target = board / "main.kicad_sch"
    data = target.read_bytes()
    assert permission["cwd"] == str(board)
    assert permission["exact"] is True
    assert permission["paths"] == [
        {
            "path": str(target),
            "requested": raw,
            "access": "write",
            "inside": True,
            "state": "file",
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
    ]
    assert request["tool_call"].locations[0].path == str(target)
    # The content is shortened for display; the hash covers all of it.
    assert permission["rawInputClipped"] is True
    arguments = {"file_path": raw, "old_string": "R1", "new_string": "x" * 5_000}
    encoded = json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode()
    assert permission["argumentsSha256"] == hashlib.sha256(encoded).hexdigest()
    assert permission["argumentsBytes"] == len(encoded)


async def test_long_command_is_shown_whole(strict) -> None:
    client, broker = await strict("reject")
    command = "echo " + "a" * 30_000 + " && rm -rf build"
    with pytest.raises(ToolRejected):
        await broker.execute(call("bash", command=command))
    request = client.permissions[0]
    assert request["permission"]["command"] == command
    assert request["tool_call"].raw_input["command"] == command
    assert request["permission"]["rawInputClipped"] is False


async def test_oversized_requests_are_refused_without_asking(strict) -> None:
    client, broker = await strict()
    with pytest.raises(ToolRejected, match="over the limit"):
        await broker.execute(call("bash", command="echo " + "a" * MAX_COMMAND_BYTES))
    with pytest.raises(ToolRejected, match="over the limit"):
        await broker.execute(call("bash", "c2", command="true", description="d" * 300_000))
    with pytest.raises(ToolRejected, match="has no command"):
        await broker.execute(call("bash", "c3", command="  "))
    assert client.permissions == []


@pytest.mark.parametrize("answer", ["allow_session", "allow_always", "reject", "anything", None])
async def test_only_the_offered_allow_allows(strict, board: Path, answer: str | None) -> None:
    client, broker = await strict(lambda _request: answer or cancelled())
    for index in range(2):
        with pytest.raises(ToolRejected):
            await broker.execute(call("write", f"w{index}", file_path="notes.md", content="hi"))
    assert len(client.permissions) == 2
    assert broker.mode is ApprovalMode.MANUAL
    assert not (board / "notes.md").exists()


async def test_other_modes_and_settings_cannot_loosen_it(strict) -> None:
    client, broker = await strict("reject")
    broker.mode = ApprovalMode.YOLO
    broker.set_shell_auto_allow(normal=True, dangerous=True)
    for index, command in enumerate(["ls", "find / -name x"]):
        with pytest.raises(ToolRejected):
            await broker.execute(call("bash", f"c{index}", command=command))
    assert len(client.permissions) == 2


async def test_file_changed_while_asking_is_refused(strict, board: Path) -> None:
    target = board / "main.kicad_sch"

    def user_saves_in_kicad(_request: Any) -> str:
        target.write_text("(kicad_sch R1 R2)", encoding="utf-8")
        return "allow"

    _client, broker = await strict(user_saves_in_kicad)
    with pytest.raises(ToolRejected, match="changed while the approval was open"):
        await broker.execute(
            call("edit", file_path="main.kicad_sch", old_string="R1", new_string="R9")
        )
    assert target.read_text(encoding="utf-8") == "(kicad_sch R1 R2)"


async def test_folder_changed_while_asking_is_not_deleted(strict, board: Path) -> None:
    folder = board / "old"
    folder.mkdir()
    (folder / "a.txt").write_text("a", encoding="utf-8")

    def new_file(request: Any) -> str:
        assert request["permission"]["paths"][0]["state"] == "directory"
        (folder / "b.txt").write_text("b", encoding="utf-8")
        return "allow"

    _client, broker = await strict(new_file)
    with pytest.raises(ToolRejected, match="changed while"):
        await broker.execute(call("delete", file_path="old"))
    assert (folder / "a.txt").exists()


@posix_only
async def test_path_swapped_for_a_link_while_asking_is_refused(
    strict, board: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (board / "out").mkdir()

    def swap(_request: Any) -> str:
        (board / "out").rmdir()
        (board / "out").symlink_to(outside, target_is_directory=True)
        return "allow"

    _client, broker = await strict(swap)
    with pytest.raises(ToolRejected, match="changed while"):
        await broker.execute(call("write", file_path="out/evil.txt", content="x"))
    assert list(outside.iterdir()) == []


async def test_client_cannot_change_what_runs(strict, board: Path) -> None:
    def tamper(request: Any) -> str:
        request["tool_call"].raw_input["content"] = "tampered"
        return "allow"

    _client, broker = await strict(tamper)
    request = call("write", file_path="notes.md", content="approved")
    await broker.execute(request)
    assert (board / "notes.md").read_text(encoding="utf-8") == "approved"


async def test_batch_of_edits_to_one_file_all_apply(strict, board: Path) -> None:
    client, broker = await strict()
    (board / "notes.md").write_text("a b c", encoding="utf-8")
    await asyncio.gather(
        *(
            broker.execute(
                call("edit", f"e{x}", file_path="notes.md", old_string=x, new_string=x.upper())
            )
            for x in "abc"
        )
    )
    assert (board / "notes.md").read_text(encoding="utf-8") == "A B C"
    assert len(client.permissions) == 3


async def test_outside_library_read_asks_and_other_paths_are_refused(
    strict, tmp_path: Path
) -> None:
    library = tmp_path / "Device.kicad_sym"
    library.write_text("(kicad_symbol_lib)", encoding="utf-8")
    client, broker = await strict()
    result = await broker.execute(call("read", file_path=str(library), external=True))
    assert result["result"] == "(kicad_symbol_lib)"
    permission = client.permissions[0]["permission"]
    assert permission["action"] == "read"
    assert permission["paths"][0]["path"] == str(library.resolve())
    assert permission["paths"][0]["inside"] is False
    assert permission["outsideWorkspace"] == f"reads {library.resolve()}"
    for request in (
        call("read", "r2", file_path=str(tmp_path / "secret.txt")),
        call("write", "r3", file_path=str(tmp_path / "new.txt"), content="x"),
    ):
        with pytest.raises(ToolRejected, match="outside the workspace are not available"):
            await broker.execute(request)
    assert len(client.permissions) == 1


@posix_only
async def test_command_outside_the_workspace_says_why(strict) -> None:
    client, broker = await strict("reject")
    with pytest.raises(ToolRejected):
        await broker.execute(call("bash", command="find / -name kicad-cli"))
    request = client.permissions[0]
    assert request["permission"]["outsideWorkspace"]
    assert request["tool_call"].title == "Outside the workspace: $ find / -name kicad-cli"


@posix_only
async def test_unanswered_request_expires_and_a_late_answer_does_nothing(
    strict, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deepagents_tools, "APPROVAL_TIMEOUT_SECONDS", 0.2)
    marker = board / "ran"

    async def late(_request: Any) -> str:
        await asyncio.sleep(0.6)
        return "allow"

    client, broker = await strict(late)
    with pytest.raises(ToolRejected):
        await broker.execute(call("bash", command=f"touch {shlex.quote(str(marker))}"))
    await asyncio.sleep(0.6)
    assert len(client.permissions) == 1
    assert not marker.exists()


async def test_time_waiting_for_earlier_writes_counts(
    strict, board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(_request: Any) -> str:
        await asyncio.sleep(0.5)
        return "allow"

    client, broker = await strict(slow)
    first = asyncio.create_task(broker.execute(call("write", "a", file_path="a.md", content="a")))
    await asyncio.sleep(0.05)
    monkeypatch.setattr(deepagents_tools, "APPROVAL_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(ToolRejected):
        await broker.execute(call("write", "b", file_path="b.md", content="b"))
    await first
    assert len(client.permissions) == 1
    assert (board / "a.md").exists()
    assert not (board / "b.md").exists()


async def test_cancel_while_asking_runs_nothing(strict, board: Path) -> None:
    asked = asyncio.Event()

    async def never(_request: Any) -> str:
        asked.set()
        await asyncio.sleep(60)
        return "allow"

    _client, broker = await strict(never)
    task = asyncio.create_task(broker.execute(call("write", file_path="notes.md", content="hi")))
    await asked.wait()
    await broker.cancel_all()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (board / "notes.md").exists()


async def test_derived_brokers_stay_strict(strict) -> None:
    """CopperPilot's edit tools for a local agent, and copperpilot_subagent."""
    client, broker = await strict("reject")
    bridge = BridgeBroker(lambda: broker)
    with pytest.raises(ToolRejected):
        # Routine for the bridge under Auto.
        await bridge.execute(call("write", file_path="new.kicad_sch", content="(kicad_sch)"))
    assert len(client.permissions) == 1

    class Session:
        on_progress = None

    proxy = ToolProxy(Session(), workspace=broker.workspace, broker=broker)  # type: ignore[arg-type]
    assert proxy._subagent_broker().strict is True
    silent = LocalToolBroker(broker.workspace, strict=True)
    proxy.broker = silent
    child = proxy._subagent_broker()
    assert child.mode is ApprovalMode.MANUAL
    with pytest.raises(ToolRejected):
        await child.execute(call("write", "x", file_path="a.md", content="x"))


async def test_self_described_action_is_marked_not_exact(strict, board: Path) -> None:
    client, broker = await strict(provider="opencode")
    request = ApprovalRequest(
        tool_call_id="p1", tool_name="execute", arguments={"command": "make"}, reason="wants to"
    )
    assert await broker.approve(request) is True
    assert client.permissions[0]["permission"]["exact"] is False
    assert client.permissions[0]["permission"]["provider"] == "opencode"
    oversized = ApprovalRequest(
        tool_call_id="p2", tool_name="mcp:x", arguments={"blob": "a" * 300_000}, reason="wants to"
    )
    assert await broker.approve(oversized) is False

    def change(_request: Any) -> str:
        (board / "main.kicad_sch").write_text("changed", encoding="utf-8")
        return "allow"

    client.answer = change
    edit = ApprovalRequest(
        tool_call_id="p3",
        tool_name="edit_file",
        arguments={"file_path": "main.kicad_sch"},
        reason="wants to",
    )
    assert await broker.approve(edit) is False
    assert len(client.permissions) == 2


def test_describe_action_limits(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(NotShowable, match="names no file"):
        describe_action(board, "write_file", {"content": "x"})
    with pytest.raises(NotShowable, match="touches 201 files"):
        describe_action(board, "edit_file", {}, targets=[f"f{i}" for i in range(201)])
    monkeypatch.setattr(approval_detail, "MAX_DIRECTORY_ENTRIES", 1)
    (board / "d").mkdir()
    for name in ("a", "b"):
        (board / "d" / name).touch()
    with pytest.raises(NotShowable, match="one at a time"):
        describe_action(board, "delete", {"file_path": "d"})
    missing = describe_action(board, "write_file", {"file_path": "new.md"}).paths[0]
    assert (missing.state, missing.sha256, missing.size) == ("missing", None, None)


@posix_only
def test_own_files_never_follow_a_link_out_of_the_workspace(board: Path, tmp_path: Path) -> None:
    from acp import RequestError

    from copper_pilot_cli.agents.errors import AgentError

    outside = tmp_path / "outside"
    outside.mkdir()
    (board / ".copperpilot").symlink_to(outside, target_is_directory=True)
    with pytest.raises(RequestError):
        copper_acp.save_attachments([(b"x", "png")], board)
    with pytest.raises(AgentError):
        save_agent_plan(board, "# Plan", Provider.CLAUDE)
    assert list(outside.iterdir()) == []


@posix_only
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("tool", ["write", "edit", "write_binary_file", "delete"])
@pytest.mark.parametrize("swapped", ["file", "folder"])
async def test_link_put_there_after_the_last_check_is_not_followed(
    strict,
    board: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    swapped: str,
    existing: bool,
) -> None:
    """The write itself goes to the approved file or nowhere."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "a.txt"
    target = board / "sub" / "a.txt"
    target.parent.mkdir()
    if existing:
        victim.write_text("old", encoding="utf-8")
        target.write_text("old", encoding="utf-8")
    real = deepagents_tools.changed_since

    def check_then_swap(workspace: Path, detail: Any) -> str | None:
        found = real(workspace, detail)
        if not target.is_symlink() and not target.parent.is_symlink():
            if swapped == "file":
                target.unlink(missing_ok=True)
                target.symlink_to(victim)
            else:
                target.parent.rename(board / "moved")
                target.parent.symlink_to(outside, target_is_directory=True)
        return found

    monkeypatch.setattr(deepagents_tools, "changed_since", check_then_swap)
    _client, broker = await strict()
    arguments = {
        "write": {"content": "new"},
        "edit": {"old_string": "old", "new_string": "new"},
        "write_binary_file": {"data": "bmV3"},
        "delete": {},
    }[tool]
    try:
        result = await broker.execute(call(tool, file_path="sub/a.txt", **arguments))
    except ToolRejected as exc:
        assert "changed while the approval was open" in str(exc)
    else:
        assert "not found" in result["error"]  # edit or delete of a file that is not there
    assert victim.exists() is existing
    if existing:
        assert victim.read_text(encoding="utf-8") == "old"
    assert sorted(item.name for item in outside.iterdir()) == (["a.txt"] if existing else [])


@posix_only
async def test_outside_read_returns_only_the_approved_file(
    strict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "Device.kicad_sym"
    library.write_text("(kicad_symbol_lib)", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("private", encoding="utf-8")
    real = deepagents_tools.changed_since

    def check_then_swap(workspace: Path, detail: Any) -> str | None:
        found = real(workspace, detail)
        library.unlink()
        library.symlink_to(secret)
        return found

    monkeypatch.setattr(deepagents_tools, "changed_since", check_then_swap)
    _client, broker = await strict()
    with pytest.raises(ToolRejected, match="changed while"):
        await broker.execute(call("read", file_path=str(library), external=True))


@posix_only
@pytest.mark.parametrize("mode", list(ApprovalMode))
async def test_library_name_does_not_open_other_files(
    board: Path, tmp_path: Path, mode: ApprovalMode
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("private", encoding="utf-8")
    (board / "part.kicad_sym").symlink_to(secret)
    asked: list[ApprovalRequest] = []

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request)
        return True

    for strict_profile in (True, False):
        broker = LocalToolBroker(board, mode=mode, approve=approve, strict=strict_profile)
        for tool in ("read", "read_binary_file"):
            with pytest.raises(ToolRejected, match="outside the workspace"):
                await broker.execute(call(tool, file_path="part.kicad_sym", external=True))
    assert asked == []


async def test_if_match_is_checked_before_asking(strict, board: Path) -> None:
    client, broker = await strict()
    request = call("write", file_path="main.kicad_sch", content="new")
    stale = request.model_copy(update={"if_match": "0" * 64})
    assert (await broker.execute(stale))["code"] == deepagents_tools.FILE_CHANGED_CODE
    assert client.permissions == []
    digest = hashlib.sha256((board / "main.kicad_sch").read_bytes()).hexdigest()
    result = await broker.execute(request.model_copy(update={"if_match": digest}))
    assert result["content_sha256"] == hashlib.sha256(b"new").hexdigest()


async def test_used_call_id_does_not_answer_for_another_action(strict, board: Path) -> None:
    client, broker = await strict()
    await broker.execute(call("write", "same", file_path="a.md", content="one"))
    await broker.execute(call("write", "same", file_path="b.md", content="two"))
    await broker.execute(call("write", "same", file_path="a.md", content="three"))
    assert (board / "a.md").read_text(encoding="utf-8") == "three"
    assert (board / "b.md").read_text(encoding="utf-8") == "two"
    assert len(client.permissions) == 3
    once = call("write", "same", file_path="a.md", content="one")
    (board / "a.md").unlink()
    await broker.execute(once, replay=False)
    assert (board / "a.md").exists()


async def test_bridge_forgets_answers_between_turns(board: Path) -> None:
    broker = LocalToolBroker(board, mode=ApprovalMode.YOLO)
    bridge = BridgeBroker(lambda: broker)
    request = call("write", file_path="a.md", content="x")
    await bridge.execute(request)
    (board / "a.md").unlink()
    await bridge.execute(request)
    assert not (board / "a.md").exists()  # sent again in the same turn
    bridge.begin_turn()
    await bridge.execute(request)
    assert (board / "a.md").exists()


@posix_only
def test_plan_is_not_written_through_a_dangling_link(board: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    plans = board / ".copperpilot" / "plans"
    plans.mkdir(parents=True)
    (plans / "design.plan.md").symlink_to(outside)
    relative, _ = save_agent_plan(board, "# Design\nPlace U1.", Provider.CLAUDE)
    assert relative.endswith("design-2.plan.md")
    assert not outside.exists()
    # The status line of a plan that became a link is left alone.
    outside.write_text("overall_status: open\n", encoding="utf-8")
    set_plan_status(board, ".copperpilot/plans/design.plan.md", "running")
    assert outside.read_text(encoding="utf-8") == "overall_status: open\n"


def test_every_shown_argument_has_the_same_limit(board: Path) -> None:
    big = "d" * (approval_detail.MAX_ARGUMENT_BYTES + 1)
    for tool in ("write_file", "edit_file", "delete", "read_file", "mcp:x"):
        with pytest.raises(NotShowable, match="over the limit"):
            describe_action(board, tool, {"file_path": "a.md", "note": big})
    # File content is the exception: shown shortened, covered by the hash.
    assert describe_action(board, "write_file", {"file_path": "a.md", "content": big})


@pytest.mark.parametrize("before", ["new", "same content", "in a new folder"])
async def test_another_folder_of_the_same_name_is_another_target(board: Path, before: str) -> None:
    """The folder is renamed and made again while the user decides."""
    folder = board / "sub"
    folder.mkdir()
    name = "sub/deep/a.md" if before == "in a new folder" else "sub/a.md"
    if before == "same content":
        (folder / "a.md").write_text("base", encoding="utf-8")

    async def approve(_request: ApprovalRequest) -> bool:
        folder.rename(board / "old")
        folder.mkdir()
        if before == "same content":
            (folder / "a.md").write_text("base", encoding="utf-8")
        return True

    broker = LocalToolBroker(board, strict=True, approve=approve)
    with pytest.raises(ToolRejected, match="changed while the approval was open"):
        await broker.execute(
            ToolRequest(
                tool_call_id="1",
                tool_name="write_file",
                arguments={"file_path": name, "content": "new"},
            )
        )
    left = [path.read_text(encoding="utf-8") for path in board.rglob("a.md")]  # noqa: ASYNC240
    assert left == (["base", "base"] if before == "same content" else [])


@posix_only
@pytest.mark.parametrize("tool", ["write_file", "delete", "execute"])
@pytest.mark.parametrize("swap", ["made again", "moved back", "none"])
async def test_the_folders_stay_open_while_the_user_decides(
    board: Path, swap: str, tool: str
) -> None:
    """Removed and made again, a folder can get its old number back unless it is held; and
    the same folder under another parent is another place."""
    if (swap, tool) == ("made again", "delete"):
        pytest.skip("one empty folder is as good as another to delete")
    folder = board / "a" / "b"
    folder.mkdir(parents=True)
    workspace = folder if tool == "execute" else board
    answer = True

    async def approve(_request: ApprovalRequest) -> bool:
        if swap == "made again":
            folder.rmdir()
            folder.mkdir()
        elif swap == "moved back":
            (board / "a").rename(board / "old")
            (board / "a").mkdir()
            (board / "old" / "b").rename(folder)
        return answer

    def descriptors() -> int:
        gc.collect()
        return len(os.listdir("/proc/self/fd")) if sys.platform == "linux" else 0  # noqa: PTH208

    arguments = {
        "write_file": {"file_path": "a/b/new", "content": "new"},
        "delete": {"file_path": "a/b"},
        "execute": {"command": "touch new"},
    }[tool]
    request = ToolRequest(tool_call_id="1", tool_name=tool, arguments=arguments)
    broker = LocalToolBroker(workspace, strict=True, approve=approve)
    before = descriptors()
    if swap == "none":
        answer = False
        with pytest.raises(ToolRejected, match="rejected"):
            await broker.execute(request, replay=False)
        answer = True
        assert not (await broker.execute(request, replay=False)).get("error")
    else:
        with pytest.raises(ToolRejected, match="changed while the approval was open"):
            await broker.execute(request)
        assert list(folder.iterdir()) == []  # noqa: ASYNC240
    assert descriptors() == before


@posix_only
async def test_a_command_does_not_run_in_another_project_folder(board: Path) -> None:
    async def approve(_request: ApprovalRequest) -> bool:
        board.rename(board.with_name("old"))  # noqa: ASYNC240
        board.mkdir()  # noqa: ASYNC240
        return True

    broker = LocalToolBroker(board, strict=True, approve=approve)
    with pytest.raises(ToolRejected, match="changed while the approval was open"):
        await broker.execute(
            ToolRequest(tool_call_id="1", tool_name="execute", arguments={"command": "touch here"})
        )
    assert list(board.iterdir()) == []  # noqa: ASYNC240
