"""server.json (the official MCP Registry entry) stays consistent with the package.

The registry proves PyPI ownership by finding ``mcp-name: <server name>`` in the
README that becomes the PyPI description; the release workflow writes the tag's
version into server.json before publishing.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
SERVER = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))


def test_readme_carries_the_ownership_line() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    # The token must end at a boundary: whitespace, a tag or the comment close.
    pattern = re.escape(f"mcp-name: {SERVER['name']}") + r"(?=\s|<|-->|$)"
    assert re.search(pattern, readme), "README.md must contain the mcp-name line"


def test_package_points_at_this_project() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert SERVER["name"].startswith("io.github.CopperPilot/")
    package = SERVER["packages"][0]
    assert package["registryType"] == "pypi"
    assert package["registryBaseUrl"] == "https://pypi.org"
    assert package["identifier"] == project["name"]
    assert package["runtimeHint"] == "uvx"
    assert package["transport"] == {"type": "stdio"}
    # `uvx copper-pilot-cli mcp` runs the copper-pilot-cli script with the mcp subcommand.
    assert package["packageArguments"] == [{"type": "positional", "value": "mcp"}]
    assert "copper-pilot-cli" in project["scripts"]
    assert package["version"] == SERVER["version"]


def test_registry_limits() -> None:
    assert 0 < len(SERVER["description"]) <= 100  # the registry rejects longer descriptions
    assert SERVER["$schema"].startswith("https://static.modelcontextprotocol.io/schemas/")
