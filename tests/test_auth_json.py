"""``auth ... --json`` and ``usage``, in this process and as real child processes."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from copper_pilot_cli import copper_config, copper_json, copper_main
from copper_pilot_cli.copper_account import (
    account_id,
    forget_account,
    known_account,
    remember_account,
)
from copper_pilot_cli.copper_auth import (
    DeviceCredential,
    DeviceLogin,
    LoginExpired,
    clear_credential,
    load_credential,
    save_credential,
)
from copper_pilot_cli.copper_config import LockBusyError, file_lock, paths

KEY = "cf_live_very_secret_key"
LIMITS = {
    "window_usage_percentage": 41.5,
    "window_open": True,
    "window_ends_at": "2027-01-01T12:00:00Z",
    "week_ends_at": "2027-01-05T00:00:00Z",
    "week_reset_state": "resets",
    "overage_valid": False,
    "overage_usage_percentage": None,
    "block_reason": None,
    "can_purchase_overage": True,
    "public_message": "",
    "user_email": "Someone@Example.test",
    "user_name": "Some One",
    "plan_tier": "pro",
}


class Service:
    """The login and usage endpoints, on a real local port."""

    def __init__(self) -> None:
        self.poll: tuple[int, dict[str, Any]] = (409, {"error_code": "FLOW_PENDING"})
        self.limits: tuple[int, dict[str, Any] | str] = (200, LIMITS)
        self.expires_in = 60
        service = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, status: int, body: dict[str, Any] | str) -> None:
                payload = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                self._answer(*service.poll)

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path.endswith("token_limits"):
                    return self._answer(*service.limits)
                self._answer(200, {"flow_token": "flow-token-1", "expires_in": service.expires_in})

            def log_message(self, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def approve(self) -> None:
        self.poll = (200, {"status": "ready", "api_key": KEY, "expires_at": "2027-02-01T00:00:00Z"})


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Service]:
    running = Service()
    monkeypatch.setenv("COPPER_PILOT_API_URL", running.url)
    yield running
    running.server.shutdown()
    running.server.server_close()


def sign_in(service: Service) -> DeviceCredential:
    credential = DeviceCredential(api_key=KEY, fingerprint="fp", base_url=service.url)
    save_credential(credential)
    return credential


async def login(**kwargs: Any) -> tuple[int, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    watch: Callable[..., None] = kwargs.pop("watch_stdin", lambda _cancel: None)
    code = await copper_json.login_json(
        open_browser=False, emit=events.append, watch_stdin=watch, **kwargs
    )
    return code, events


async def test_login_reports_each_step_and_saves_the_login(service: Service) -> None:
    service.approve()
    code, events = await login()
    assert code == 0
    assert [event["event"] for event in events] == ["starting", "waiting", "approved"]
    assert events[1]["url"] == f"{service.url}/createKey?flow_token=flow-token-1"
    assert events[1]["expiresAt"].endswith("Z") and events[1]["browserOpened"] is False
    identifier = account_id(service.url, "someone@example.test")
    assert events[2] == {
        "event": "approved",
        "alreadyLoggedIn": False,
        "baseUrl": service.url,
        "accountId": identifier,
    }
    assert KEY not in json.dumps(events)
    credential = load_credential()
    assert credential is not None and credential.api_key == KEY
    assert known_account(credential) == identifier
    stored = (paths().state / "account.json").read_text()
    assert KEY not in stored and "example" not in stored.lower()
    # A second login has nothing to do; --force starts over.
    assert [event["event"] for event in (await login())[1]] == ["starting", "approved"]
    assert len((await login(force=True))[1]) == 3


@pytest.mark.parametrize(
    ("poll", "last"),
    [
        ((410, {"error_code": "FLOW_EXPIRED"}), {"event": "expired"}),
        ((401, {"error_code": "FLOW_INVALID"}), {"event": "error", "code": "rejected"}),
        (
            (409, {"error_code": "FLOW_FAILED", "message": f"see createKey {KEY}"}),
            {"event": "error", "code": "rejected", "message": "Device login failed."},
        ),
        (
            (409, {"error_code": f"odd {KEY}", "message": f"{KEY}"}),
            {"event": "error", "code": "rejected", "message": "Device login failed."},
        ),
        ((409, {"error_code": "FLOW_EXPIRED"}), {"event": "expired"}),
        ((500, {}), {"event": "error", "code": "network"}),
    ],
)
async def test_login_ends_with_one_clear_outcome(
    service: Service, poll: tuple[int, dict[str, Any]], last: dict[str, Any]
) -> None:
    service.poll = poll
    code, events = await login()
    assert code == 1
    assert events[-1].items() >= last.items()
    assert "flow-token-1" not in json.dumps(events[-1]), "errors must not repeat the login URL"
    assert KEY not in json.dumps(events)
    assert load_credential() is None


async def test_login_expires_by_itself_and_reports_no_connection(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.expires_in = 1
    assert (await login())[1][-1] == {"event": "expired"}
    monkeypatch.setenv("COPPER_PILOT_API_URL", "http://127.0.0.1:9")
    code, events = await login()
    assert code == 1 and events[-1]["code"] == "network"


async def test_login_is_cancelled_when_stdin_closes(service: Service) -> None:
    loop = asyncio.get_running_loop()
    code, events = await login(watch_stdin=lambda cancel: loop.call_later(0.1, cancel))
    assert code == 130 and events[-1] == {"event": "cancelled"}


def _child(service: Service, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - our own module
        [sys.executable, "-m", "copper_pilot_cli", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "COPPER_PILOT_API_URL": service.url},
    )


@pytest.mark.parametrize("how", ["stdin", "sigterm"])
def test_a_real_login_process_can_be_cancelled(service: Service, how: str) -> None:
    if how == "sigterm" and os.name == "nt":
        pytest.skip("Windows has no SIGTERM handler: the process just ends")
    child = _child(service, "auth", "login", "--json", "--no-browser")
    assert child.stdin is not None and child.stdout is not None
    assert json.loads(child.stdout.readline())["event"] == "starting"
    assert json.loads(child.stdout.readline())["event"] == "waiting"
    if how == "stdin":
        child.stdin.close()
    else:
        child.send_signal(signal.SIGTERM)
    assert json.loads(child.stdout.readline()) == {"event": "cancelled"}
    assert child.wait(20) == 130
    for stream in (child.stdin, child.stdout, child.stderr):
        assert stream is not None
        stream.close()


async def test_status(service: Service) -> None:
    async def status(**kwargs: Any) -> tuple[int, dict[str, Any]]:
        out: list[dict[str, Any]] = []
        return await copper_json.status_json(emit=out.append, **kwargs), out[0]

    code, out = await status(validate=True)
    assert (code, out["authenticated"], out["valid"], out["error"]) == (1, False, None, None)
    sign_in(service)
    code, out = await status()
    assert (code, out["authenticated"], out["valid"], out["accountId"]) == (0, True, None, None)
    code, out = await status(validate=True)
    assert (code, out["valid"]) == (0, True)
    assert out["accountId"] == account_id(service.url, "someone@example.test")
    assert KEY not in json.dumps(out)
    service.limits = (503, {})
    code, out = await status(validate=True)
    assert (code, out["valid"], out["error"]) == (0, None, "network")
    service.limits = (401, {})
    code, out = await status(validate=True)
    assert (code, out["valid"], out["error"]) == (1, False, None)
    paths().auth.write_text("{")
    code, out = await status()
    assert (code, out["authenticated"], out["error"]) == (1, False, "unreadable")


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["copper-pilot", *args])
    with pytest.raises(SystemExit) as stopped:
        copper_main.cli_main()
    return int(stopped.value.code or 0)


def test_logout_forgets_the_account(
    service: Service, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    credential = sign_in(service)
    assert _run(monkeypatch, "usage", "--json") == 0
    assert known_account(credential) is not None
    capsys.readouterr()
    assert _run(monkeypatch, "auth", "logout", "--json") == 0
    assert _run(monkeypatch, "auth", "logout", "--json") == 0
    lines = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in lines] == [{"loggedOut": True}, {"loggedOut": False}]
    assert known_account(credential) is None


def test_usage(
    service: Service, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, "usage", "--json") == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "login_required"
    sign_in(service)
    assert _run(monkeypatch, "usage", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["account"] == {"email": "Someone@Example.test", "name": "Some One"}
    assert out["plan"] == "pro" and out["blocked"] is None
    assert out["window"] == {"open": True, "usedPercent": 41.5, "endsAt": "2027-01-01T12:00:00Z"}
    assert out["week"] == {"state": "resets", "endsAt": "2027-01-05T00:00:00Z"}
    assert out["overage"] == {"active": False, "usedPercent": None, "canPurchase": True}
    assert _run(monkeypatch, "usage") == 0
    assert capsys.readouterr().out.startswith("Plan: pro\nCurrent usage window: 42% used")
    service.limits = (200, {**LIMITS, "block_reason": "weekly", "public_message": "Spent."})
    assert _run(monkeypatch, "usage", "--json") == 0
    assert json.loads(capsys.readouterr().out)["blocked"] == {
        "reason": "weekly",
        "resetsAt": "2027-01-05T00:00:00Z",
        "message": "Spent.",
    }
    service.limits = (500, {})
    assert _run(monkeypatch, "usage", "--json") == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "network"


def test_json_only_flags_are_refused_without_json(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run(monkeypatch, "auth", "status", "--validate") == 2


def test_network_messages_never_repeat_the_url() -> None:
    request = httpx.Request("GET", "https://example.test/?flow_token=secret")
    error = httpx.HTTPStatusError("secret", request=request, response=httpx.Response(502))
    assert "secret" not in copper_json._network_message(error)


async def test_an_approval_that_arrives_after_expiry_is_not_saved(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.approve()
    flow = DeviceLogin()
    started = await flow.start()
    real_get = httpx.AsyncClient.get

    async def slow_get(self: Any, *args: Any, **kwargs: Any) -> httpx.Response:
        answer = await real_get(self, *args, **kwargs)
        started.started -= started.expires_in  # the flow ran out while we waited
        return answer

    monkeypatch.setattr(httpx.AsyncClient, "get", slow_get)
    with pytest.raises(LoginExpired):
        await flow.wait(started)
    assert load_credential() is None


def test_an_older_login_does_not_push_out_the_newer_account(service: Service) -> None:
    """Two logins at once: A saves, B saves and learns its account, then A learns its own."""
    first = DeviceCredential(api_key=KEY + "a", fingerprint="fp", base_url=service.url)
    second = DeviceCredential(api_key=KEY + "b", fingerprint="fp", base_url=service.url)
    save_credential(first)
    save_credential(second)
    newer = remember_account(second, {"user_email": "b@example.test"})
    older = remember_account(first, {"user_email": "a@example.test"})
    assert older == account_id(service.url, "a@example.test")
    assert newer is not None and known_account(second) == newer
    forget_account()  # a logout that lost the race to the second login
    assert known_account(second) == newer
    clear_credential()
    forget_account()
    assert known_account(second) is None
    assert remember_account(second, {"user_email": "b@example.test"}) == newer
    assert known_account(second) is None, "nothing is remembered after a logout"


_COMMITS = """
import sys
from copper_pilot_cli.copper_account import known_account, remember_account
from copper_pilot_cli.copper_auth import DeviceCredential, save_credential
name = sys.argv[1]
for index in range(40):
    credential = DeviceCredential(f"cf_live_{name}_{index}", "fp", "https://example.test")
    save_credential(credential)
    remember_account(credential, {"user_email": f"{name}@example.test"})
"""


def test_logins_in_several_processes_always_leave_the_account_of_the_stored_one() -> None:
    children = [
        subprocess.Popen([sys.executable, "-c", _COMMITS, name])  # noqa: S603 - our own code
        for name in ("a", "b", "c")
    ]
    assert [child.wait(60) for child in children] == [0, 0, 0]
    credential = load_credential()
    assert credential is not None
    name = credential.api_key.split("_")[2]
    assert known_account(credential) == account_id("https://example.test", f"{name}@example.test")


@pytest.mark.parametrize(
    "answer",
    [
        *("<html>Sign in to the Wi-Fi</html>", "[]", "{}", "null", ""),
        {"error": "upstream unavailable"},
        {**LIMITS, "window_usage_percentage": None},
        {**LIMITS, "window_open": "yes"},
        {name: value for name, value in LIMITS.items() if name != "overage_valid"},
        {name: value for name, value in LIMITS.items() if name != "week_reset_state"},
    ],
)
async def test_an_answer_that_makes_no_sense_is_an_error(
    service: Service, answer: str | dict[str, Any]
) -> None:
    sign_in(service)
    service.limits = (200, answer)
    out: list[dict[str, Any]] = []
    assert await copper_json.status_json(True, emit=out.append) == 0
    assert (out[0]["valid"], out[0]["error"]) == (None, "network")
    assert await copper_json.usage_command(as_json=True, emit=out.append) == 1
    assert out[1]["error"]["code"] == "internal"
    service.approve()
    _code, events = await login(force=True)
    assert [event["event"] for event in events] == ["starting", "waiting", "approved"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "x", None, [], 10**400])
def test_usage_is_always_json(value: Any) -> None:
    names = [*LIMITS, "overage_usage_percentage", "block_reason"]
    view = copper_json.usage_view({**dict.fromkeys(names, value), "overage_valid": True}, None)
    json.dumps(view, allow_nan=False)


class _Unusable:
    """A state folder where one helper file cannot be made, changed or deleted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        self.path = paths().state / name
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.mkdir()  # no open, replace or unlink works on it, for root and Windows too
        (self.path / "keep").touch()
        monkeypatch.setattr(copper_config, "_STATE_LOCK_SECONDS", 0.1)


@pytest.mark.parametrize("name", [".auth.json.lock", "account.json"])
async def test_signing_in_and_out_needs_no_helper_files(
    service: Service, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    broken = _Unusable(monkeypatch, name)
    service.approve()
    code, events = await login()
    assert (code, events[-1]["event"]) == (0, "approved")
    assert events[-1]["accountId"] == account_id(service.url, "someone@example.test")
    assert load_credential() is not None
    out: list[dict[str, Any]] = []
    assert copper_json.logout_json(out.append) == 0
    assert out == [{"loggedOut": True}] and load_credential() is None
    assert (broken.path / "keep").exists()


def test_a_lock_that_cannot_be_had_does_not_stop_a_login(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody holds it and hangs, there are no locks here, or releasing it fails."""
    monkeypatch.setattr(copper_config, "_STATE_LOCK_SECONDS", 0.1)

    def no_locks(_path: Path) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    for broken in (lambda _path: None, no_locks):
        with monkeypatch.context() as patch:
            patch.setattr(copper_config, "_try_lock", broken)
            sign_in(service)
            assert clear_credential() is True
    with file_lock(paths().auth.with_name(".auth.json.lock")):
        sign_in(service)

    def fails(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(errno.EACCES, "no")

    with monkeypatch.context() as patch:
        with file_lock(paths().state / "other.lock", remove=True):
            patch.setattr(Path, "unlink", fails)
    with pytest.raises(LockBusyError):
        with file_lock(paths().state / "a.lock"), file_lock(paths().state / "a.lock"):
            pass
