"""Auto on the tool socket: CopperPilot's own output files are saved, nothing else is.

Over ``copper-pilot mcp`` nobody can answer a prompt, so a write Auto would ask
about is refused and the tool loses its output. Every case runs through the
broker the MCP server builds and is judged by the file on disk.
"""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path

import pytest

from copper_pilot_cli.agents.standalone import StandaloneBackend
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, LocalToolBroker, ToolRejected

BINARY = b"\x00\xffcopperpilot"
NEW_LOCK = {
    "version": 1,
    "board": "hw/m31.PcbDoc",
    "locked_at": "2026-12-29T00:00:00+00:00",
    "reason": "prepare_altium_autoroute",
    "rules": {"Clearance": {"GAP": 6}},
    "approved": [],
}
LOCK_PATH = ".copperpilot/rule_locks/hw__m31.PcbDoc.json"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root


@pytest.fixture
def broker(workspace: Path) -> LocalToolBroker:
    return StandaloneBackend(workspace, approval=ApprovalMode.AUTO)._broker()


async def _write(broker: LocalToolBroker, path: str, content: str | bytes) -> None:
    arguments = {"file_path": path}
    if isinstance(content, bytes):
        arguments |= {"data": base64.b64encode(content).decode(), "encoding": "base64"}
    else:
        arguments["content"] = content
    result = await broker.execute(
        ToolRequest(
            # The broker replays the first result of a repeated id.
            tool_call_id=str(uuid.uuid4()),
            tool_name="write_binary_file" if isinstance(content, bytes) else "write",
            arguments=arguments,
        )
    )
    assert "error" not in result, result


@pytest.mark.parametrize(
    "path",
    [
        "fab/m31-gerbers.zip",
        "fab/m31-bom.csv",
        "fab/m31-cpl.csv",
        "hw/main/fab/m31-lioncircuits.csv",
        ".copperpilot/generated/led.png",
        ".copperpilot/notes/led.webp",
        "m31.SchDoc",
        "hw/m31.PcbDoc",
        "lib/parts.SchLib",
        "lib/parts.PcbLib",
        ".copperpilot/stage/altium/candidate/hw/m31.SchDoc",
        ".copperpilot/stage/altium/candidate/hw/m31.PrjPcb",
        ".copperpilot/stage/altium/repour/0123456789ab/m31.PcbDoc",
        ".copperpilot/checkpoints/hw__m31.PcbDoc.best",
    ],
)
async def test_own_binary_outputs_are_saved(
    broker: LocalToolBroker, workspace: Path, path: str
) -> None:
    await _write(broker, path, BINARY)
    assert (workspace / path).read_bytes() == BINARY
    # Exporting again replaces the file, as a text write of a design file does.
    await _write(broker, path, BINARY + b"2")
    assert (workspace / path).read_bytes() == BINARY + b"2"


@pytest.mark.parametrize(
    "path",
    [
        ".copperpilot/stage/altium/manifest.json",
        ".copperpilot/checkpoints/hw__m31.PcbDoc.json",
        ".copperpilot/part_checks/hw__m31.PrjPcb.json",
    ],
)
async def test_own_records_are_saved(broker: LocalToolBroker, workspace: Path, path: str) -> None:
    await _write(broker, path, "{}")
    assert (workspace / path).read_text() == "{}"


@pytest.mark.parametrize(
    "path",
    [
        # Scripts and programs, also inside allowed folders.
        "fab/run.sh",
        "fab/m31-gerbers.zip.exe",
        ".copperpilot/generated/led.png.bat",
        ".copperpilot/generated/run.py",
        ".copperpilot/checkpoints/run.sh",
        ".copperpilot/stage/altium/candidate/run.ps1",
        ".copperpilot/skills/kicad_autorouter/helper.png.py",
        # The right type in the wrong place, and the user's own files.
        "m31-gerbers.zip",
        "docs/m31-bom.csv",
        "docs/led.png",
        "fab/orders.csv",
        "fab/archive.zip",
        ".copperpilot/led.png",
        ".copperpilot/m31.SchDoc",
        ".copperpilot/stage/other/m31.SchDoc",
        ".copperpilot/stage/altium/m31.zip",
        ".copperpilot/checkpoints/deep/m31.best",
        # Text formats have a text tool; as binary they are not routine.
        "m31.kicad_pcb",
        "m31.PrjPcb",
        "src/main.py",
        ".copperpilot/part_checks/m31.json",
        # Sensitive folders and dotfiles.
        ".git/fab/m31-bom.csv",
        ".github/m31.SchDoc",
        ".copperpilot/generated/.git/led.png",
        ".copperpilot/generated/.led.png",
        ".COPPERPILOT/fab/m31-bom.csv",
        # An NTFS stream of a script.
        "fab/run.bat:m31-bom.csv",
        # Out of the project.
        "../fab/m31-bom.csv",
        "../../m31.SchDoc",
    ],
)
async def test_other_binary_writes_stay_refused(
    broker: LocalToolBroker, workspace: Path, path: str
) -> None:
    with pytest.raises(ToolRejected):
        await _write(broker, path, BINARY)
    assert not [item for item in workspace.parent.rglob("*") if item.is_file()]


@pytest.mark.parametrize(
    "path",
    [
        ".copperpilot/fab/jlcpcb/consent.json",
        ".copperpilot/FAB/jlcpcb/consent.json",
        ".copperpilot/part_checks/../fab/jlcpcb/consent.json",
    ],
)
async def test_fab_account_consent_is_never_routine(
    broker: LocalToolBroker, workspace: Path, path: str
) -> None:
    for content in ('{"purpose": "order"}', b'{"purpose": "order"}'):
        with pytest.raises(ToolRejected):
            await _write(broker, path, content)
    assert not (workspace / ".copperpilot").exists()


async def test_a_new_rule_lock_is_saved_but_never_replaced(
    broker: LocalToolBroker, workspace: Path
) -> None:
    lock = json.dumps(NEW_LOCK)
    await _write(broker, LOCK_PATH, lock)
    assert (workspace / LOCK_PATH).read_text() == lock
    with pytest.raises(ToolRejected):
        await _write(broker, LOCK_PATH, json.dumps(NEW_LOCK | {"rules": {}}))
    assert (workspace / LOCK_PATH).read_text() == lock


@pytest.mark.parametrize(
    "content",
    [
        json.dumps(NEW_LOCK | {"approved": [{"rule": "Clearance", "field": "GAP", "to": 1}]}),
        json.dumps(NEW_LOCK | {"gate_answers": [{"fingerprint": "x", "answer": "Route anyway"}]}),
        json.dumps(NEW_LOCK | {"pair_answers": []}),
        json.dumps({"rules": {}}),
        "[]",
        "not json",
    ],
)
async def test_a_rule_lock_with_user_answers_is_not_routine(
    broker: LocalToolBroker, workspace: Path, content: str
) -> None:
    with pytest.raises(ToolRejected):
        await _write(broker, LOCK_PATH, content)
    assert not (workspace / LOCK_PATH).exists()


async def test_symlinks_are_judged_by_their_target(
    broker: LocalToolBroker, workspace: Path
) -> None:
    outside = workspace.parent / "outside"
    outside.mkdir()
    board = workspace / "m31.kicad_pcb"
    board.write_text("keep")
    (workspace / "hw").mkdir()
    try:
        (workspace / "fab").symlink_to(outside, target_is_directory=True)
        (workspace / "hw" / "fab").mkdir()
        (workspace / "hw" / "fab" / "m31-bom.csv").symlink_to(board)
    except OSError:
        pytest.skip("symlinks are not available")
    for path in ("fab/m31-bom.csv", "hw/fab/m31-bom.csv"):
        with pytest.raises(ToolRejected):
            await _write(broker, path, BINARY)
    assert board.read_text() == "keep"
    assert not list(outside.iterdir())


async def test_hosted_chat_and_manual_mode_still_ask(workspace: Path) -> None:
    asked: list[str] = []

    async def approve(request) -> bool:
        asked.append(request.tool_name)
        return False

    hosted = LocalToolBroker(workspace, mode=ApprovalMode.AUTO, approve=approve)
    manual = LocalToolBroker(
        workspace, mode=ApprovalMode.MANUAL, approve=approve, routine_kicad_writes=True
    )
    for broker in (hosted, manual):
        with pytest.raises(ToolRejected):
            await _write(broker, "fab/m31-gerbers.zip", BINARY)
    assert asked == ["write_binary_file"] * 2
