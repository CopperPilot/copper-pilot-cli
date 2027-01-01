"""Nothing but the CLI itself may use the user's own ~/.copper-pilot by accident."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from copper_pilot_cli import copper_config
from copper_pilot_cli.copper_config import RealHomeRefused, app_home, paths

ROOT = Path(__file__).resolve().parents[1]
USE = "from copper_pilot_cli.copper_config import paths; print(paths().auth)"


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A pretend account home; these tests never come near the real one."""
    monkeypatch.setattr(copper_config, "_account_home", lambda: tmp_path)
    monkeypatch.delenv(copper_config.REAL_HOME_ENV, raising=False)
    (tmp_path / ".copper-pilot/.state").mkdir(parents=True)
    return tmp_path


def test_every_way_to_the_real_home_is_refused(
    account: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = account / ".copper-pilot"
    ways = [str(real), str(real / "inner"), str(account / "x" / ".." / ".copper-pilot")]
    linked, half = tmp_path / "linked", tmp_path / "half"
    half.mkdir()
    try:
        linked.symlink_to(real, target_is_directory=True)
        (half / ".state").symlink_to(real / ".state", target_is_directory=True)
        ways += [str(linked), str(half)]
    except OSError:
        pass  # no symbolic links here
    for way in ways:
        monkeypatch.setenv("COPPER_PILOT_CLI_HOME", way)
        with pytest.raises(RealHomeRefused, match="COPPER_PILOT_CLI_HOME"):
            paths()
    monkeypatch.setenv("COPPER_PILOT_CLI_HOME", str(tmp_path / "other"))
    assert app_home() == tmp_path / "other"
    monkeypatch.delenv("COPPER_PILOT_CLI_HOME")
    monkeypatch.setattr(Path, "home", lambda: account)
    with pytest.raises(RealHomeRefused):
        paths()
    monkeypatch.setenv("COPPER_PILOT_REAL_HOME", "allow")
    assert app_home() == real


def _environment(**changes: str) -> dict[str, str]:
    """As a terminal would have it: no trace of this test run."""
    hidden = ("PYTEST", "COPPER_PILOT")
    kept = {key: value for key, value in os.environ.items() if not key.startswith(hidden)}
    return {**kept, "PYTHONPATH": str(ROOT / "src"), "COPPER_PILOT_REAL_HOME": "", **changes}


def _run(*command: str, **changes: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - this interpreter, our own arguments
        [sys.executable, *command],
        env=_environment(**changes),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _real() -> str:
    """A folder that does not exist inside the real home: a broken guard still harms nothing."""
    account = copper_config._account_home()
    assert account is not None
    return str(account / ".copper-pilot" / "guard-test-never-made")


def test_a_script_outside_the_tests_is_refused(tmp_path: Path) -> None:
    script = tmp_path / "stress.py"
    script.write_text(USE)
    refused = _run(str(script), COPPER_PILOT_CLI_HOME=_real())
    assert refused.returncode != 0 and "RealHomeRefused" in refused.stderr
    fine = _run(str(script), COPPER_PILOT_CLI_HOME=str(tmp_path / "home"))
    assert str(tmp_path / "home") in fine.stdout
    meant = _run(str(script), COPPER_PILOT_CLI_HOME=_real(), COPPER_PILOT_REAL_HOME="allow")
    assert _real() in meant.stdout


def test_a_test_file_without_our_conftest_is_refused(tmp_path: Path) -> None:
    test = tmp_path / "test_stress.py"
    test.write_text(f"def test_it():\n    {USE}\n")
    for extra in ([], ["--noconftest"]):
        result = _run("-m", "pytest", "-q", *extra, str(test), COPPER_PILOT_CLI_HOME=_real())
        assert result.returncode == 1 and "RealHomeRefused" in result.stdout


def test_a_cli_started_by_a_script_is_refused_too(tmp_path: Path) -> None:
    script = tmp_path / "drive.py"
    inner = [sys.executable, "-m", "copper_pilot_cli", "auth", "status"]
    script.write_text(
        "import subprocess, copper_pilot_cli.copper_config\n"
        f"print(subprocess.run({inner!r}, capture_output=True, text=True).stderr)"
    )
    result = _run(str(script), COPPER_PILOT_CLI_HOME=_real())
    assert "RealHomeRefused" in result.stdout


@pytest.mark.parametrize(
    "argv0", ["/x/bin/copper-pilot", "copper-pilot.exe", "/x/bin/copper-pilot-cli"]
)
def test_the_cli_itself_is_not_refused(argv0: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("COPPER_PILOT_REAL_HOME", raising=False)
    monkeypatch.delitem(sys.modules, "pytest")
    monkeypatch.setattr(sys, "argv", ["/x/stress.py"])
    assert copper_config.refuse_real_home() is True
    monkeypatch.setattr(sys, "argv", [argv0])
    assert copper_config.refuse_real_home() is False


def test_a_library_user_of_the_published_package_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("COPPER_PILOT_REAL_HOME", raising=False)
    monkeypatch.delitem(sys.modules, "pytest")
    monkeypatch.setattr(sys, "argv", ["/home/me/agent.py"])
    monkeypatch.setattr(
        copper_config, "__file__", str(tmp_path / "site-packages/copper_pilot_cli/c.py")
    )
    assert copper_config.refuse_real_home() is False
