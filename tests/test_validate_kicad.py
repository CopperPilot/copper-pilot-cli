"""kicad-cli ERC position units; no KiCad and no credential required."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from copper_pilot_cli.validate.kicad import KicadCli, _rescale_positions


def erc_report(*, version: str = "9.0.9", units: str = "mm") -> dict[str, Any]:
    """A kicad-cli 9 ERC report as it arrives from the JSON output file."""
    return {
        "kicad_version": version,
        "coordinate_units": units,
        "sheets": [
            {
                "path": "/",
                "violations": [
                    {
                        "severity": "error",
                        "type": "pin_not_connected",
                        "description": "Pin 1 of J1 unconnected",
                        "items": [
                            {"description": "Symbol J1", "pos": {"x": 0.508, "y": 0.4699}},
                            {"description": "Symbol U1", "pos": {"x": 0.4064, "y": 0.7747}},
                        ],
                    }
                ],
            }
        ],
    }


def first_pos(report: dict[str, Any]) -> dict[str, Any]:
    return report["sheets"][0]["violations"][0]["items"][0]["pos"]


def test_rescale_positions_restores_millimetres_for_kicad_9() -> None:
    report = erc_report()

    _rescale_positions(report)

    pos = first_pos(report)
    assert pos["x"] == pytest.approx(50.8)
    assert pos["y"] == pytest.approx(46.99)
    second = report["sheets"][0]["violations"][0]["items"][1]["pos"]
    assert second == {"x": pytest.approx(40.64), "y": pytest.approx(77.47)}


def test_rescale_positions_leaves_kicad_10_alone() -> None:
    report = erc_report(version="10.0.4")

    _rescale_positions(report)

    assert first_pos(report) == {"x": 0.508, "y": 0.4699}


def test_rescale_positions_leaves_other_units_alone() -> None:
    report = erc_report(units="mils")

    _rescale_positions(report)

    assert first_pos(report) == {"x": 0.508, "y": 0.4699}


def test_rescale_positions_ignores_missing_version() -> None:
    report = erc_report()
    del report["kicad_version"]

    _rescale_positions(report)

    assert first_pos(report) == {"x": 0.508, "y": 0.4699}


def test_rescale_positions_tolerates_malformed_entries() -> None:
    report: dict[str, Any] = {
        "kicad_version": "9.0.9",
        "coordinate_units": "mm",
        "sheets": [
            None,
            {"violations": [None, {"items": [None, {"pos": None}, {"pos": {"x": "0.5"}}]}]},
            {"violations": None},
            {"violations": [{"items": [{"pos": {"x": 1, "y": 2, "z": 3}}]}]},
        ],
    }

    _rescale_positions(report)

    assert report["sheets"][1]["violations"][1]["items"][2] == {"pos": {"x": "0.5"}}
    assert report["sheets"][3]["violations"][0]["items"][0]["pos"] == {
        "x": 100.0,
        "y": 200.0,
        "z": 3,
    }


def test_rescale_positions_ignores_non_list_sheets() -> None:
    report: dict[str, Any] = {"kicad_version": "9.0.9", "coordinate_units": "mm", "sheets": "/"}

    _rescale_positions(report)


def test_erc_rescales_what_kicad_9_writes(tmp_path: Path) -> None:
    stub = tmp_path / "kicad-cli"
    stub.write_text(
        f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
out = args[args.index("--output") + 1]
report = {{
    "kicad_version": "9.0.9",
    "coordinate_units": "mm",
    "sheets": [
        {{
            "path": "/",
            "violations": [
                {{
                    "severity": "error",
                    "items": [{{"description": "Symbol J1", "pos": {{"x": 0.508, "y": 0.4699}}}}],
                }}
            ],
        }}
    ],
}}
with open(out, "w", encoding="utf-8") as handle:
    json.dump(report, handle)
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    schematic = tmp_path / "board.kicad_sch"
    schematic.write_text("(kicad_sch (version 20231120))\n", encoding="utf-8")
    output = tmp_path / "erc.json"

    report = KicadCli(stub).erc(schematic, output)

    assert first_pos(report) == {"x": pytest.approx(50.8), "y": pytest.approx(46.99)}
    assert first_pos(json.loads(output.read_text(encoding="utf-8")))["x"] == 0.508
