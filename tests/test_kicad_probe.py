"""The commands that look for KiCad run once, and ask once."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from copper_pilot_cli import kicad_probe
from copper_pilot_cli.copper_protocol import ToolRequest
from copper_pilot_cli.copper_tools import ApprovalMode, ApprovalRequest, LocalToolBroker

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses a shell script as kicad-cli")


class Kicad:
    """A ``kicad-cli`` in PATH that counts how often it runs, and somebody who says yes."""

    def __init__(self, folder: Path, root: Path) -> None:
        self.program = folder / "kicad-cli"
        self.runs = root / "runs"
        self.asked: list[str] = []
        self.install("10.0.1")

    def install(self, version: str) -> None:
        self.program.parent.mkdir(parents=True, exist_ok=True)
        self.program.write_text(
            f"#!/bin/sh\necho x >> '{self.runs}'\n[ \"$1\" = fail ] && exit 3\necho {version}\n"
        )
        self.program.chmod(0o755)

    def times(self) -> int:
        return len(self.runs.read_text().split()) if self.runs.exists() else 0

    async def approve(self, request: ApprovalRequest) -> bool:
        self.asked.append(request.arguments["command"])
        return True

    def broker(self, workspace: Path, **options: Any) -> LocalToolBroker:
        workspace.mkdir(exist_ok=True)
        return LocalToolBroker(workspace, approve=self.approve, **options)


async def run(broker: LocalToolBroker, command: str) -> dict[str, Any]:
    return await broker.execute(
        ToolRequest(tool_call_id="1", tool_name="execute", arguments={"command": command}),
        replay=False,
    )


@pytest.fixture
def kicad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Kicad:
    monkeypatch.setattr(kicad_probe, "_answers", {})
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return Kicad(tmp_path / "bin", tmp_path)


@pytest.mark.parametrize("strict", [False, True])
async def test_each_is_asked_about_and_run_once(kicad: Kicad, tmp_path: Path, strict: bool) -> None:
    probes = ["which kicad-cli", f"{kicad.program} --version", "kicad-cli --version"]
    first: dict[str, Any] = {}
    for name in ("a", "b"):  # two chats of one process
        broker = kicad.broker(tmp_path / name, strict=strict)
        for _ in range(3):
            for command in probes:
                result = await run(broker, command)
                assert result == first.setdefault(command, result)
    assert kicad.asked == probes
    assert kicad.times() == 2  # `which` does not start it
    assert first[probes[0]]["result"].strip() == str(kicad.program)
    assert first[probes[1]]["result"].strip() == "10.0.1"


@pytest.mark.parametrize("event", ["update", "remove", "failure", "first in PATH"])
async def test_it_is_looked_up_again(
    kicad: Kicad, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    broker = kicad.broker(tmp_path / "a", mode=ApprovalMode.YOLO)
    assert (await run(broker, "kicad-cli --version"))["result"].strip() == "10.0.1"
    if event == "update":
        kicad.install("10.0.22")
    elif event == "remove":
        kicad.program.unlink()
    elif event == "failure":
        assert (await run(broker, f"{kicad.program} fail"))["exit_code"] == 3
    else:
        Kicad(tmp_path / "new", tmp_path).install("11.0.0")
        monkeypatch.setenv("PATH", f"{tmp_path / 'new'}{os.pathsep}{os.environ['PATH']}")
    before = kicad.times()
    result = await run(broker, "kicad-cli --version")
    if event == "remove":
        assert result.get("exit_code") != 0 or "10.0.1" not in result["result"]
        return
    assert kicad.times() == before + 1
    versions = {"update": "10.0.22", "failure": "10.0.1", "first in PATH": "11.0.0"}
    assert result["result"].strip() == versions[event]


@pytest.mark.parametrize(
    "command",
    [
        "./kicad-cli --version",
        "{project}/kicad-cli --version",
        "{link}/kicad-cli --version",
        "kicad-cli --version; echo more",
        "kicad-cli --version | cat",
        "$(echo {bin}/kicad-cli) --version",
        "{bin}/kicad-cli sch --version",
        "which kicad-cli && echo more",
        "which -a kicad-cli",
    ],
)
async def test_anything_else_is_asked_about_every_time(
    kicad: Kicad, tmp_path: Path, command: str
) -> None:
    project = tmp_path / "a"
    Kicad(project, tmp_path)
    (tmp_path / "link").symlink_to(project)
    places = {"project": project, "link": tmp_path / "link", "bin": kicad.program.parent}
    broker = kicad.broker(project)
    for count in (1, 2, 3):
        await run(broker, command.format(**places))
        assert len(kicad.asked) == count


async def test_a_program_found_in_the_project_is_not_remembered(
    kicad: Kicad, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "a"
    Kicad(project, tmp_path)
    for path in (str(project), "."):
        monkeypatch.setenv("PATH", f"{path}{os.pathsep}{os.environ['PATH']}")
        broker = kicad.broker(project)
        for _ in range(2):
            await run(broker, "which kicad-cli")
            await run(broker, "kicad-cli --version")
    assert len(kicad.asked) == 8


@pytest.mark.parametrize("entry", [".", "bin"])
@pytest.mark.parametrize("place", ["first", "last"])
async def test_nothing_is_remembered_with_a_relative_folder_in_path(
    kicad: Kicad, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, place: str
) -> None:
    broker = kicad.broker(tmp_path / "a", strict=True)
    assert (await run(broker, "kicad-cli --version"))["result"].strip() == "10.0.1"
    paths = [entry, os.environ["PATH"]]
    monkeypatch.setenv("PATH", os.pathsep.join(paths if place == "first" else paths[::-1]))
    own = Kicad(tmp_path / "a" / entry, tmp_path)
    for version in ("10.0.7", "10.0.8"):
        own.install(version)
        expected = version if place == "first" else "10.0.1"
        assert (await run(broker, "kicad-cli --version"))["result"].strip() == expected
    other = kicad.broker(tmp_path / "b", strict=True)
    assert (await run(other, "kicad-cli --version"))["result"].strip() == "10.0.1"
    assert len(kicad.asked) == 4


async def test_what_was_refused_is_not_known(kicad: Kicad, tmp_path: Path) -> None:
    async def no(_request: ApprovalRequest) -> bool:
        return False

    kicad.approve = no  # ty: ignore[invalid-assignment]
    broker = kicad.broker(tmp_path / "a")
    for _ in range(2):
        with pytest.raises(Exception, match="rejected"):
            await run(broker, "which kicad-cli")
    assert kicad.times() == 0
