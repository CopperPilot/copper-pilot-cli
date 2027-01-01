"""Browser device login and private credential persistence."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import re
import socket
import stat
import tempfile
import time
import webbrowser
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from copper_pilot_cli._version import __version__
from copper_pilot_cli.copper_config import api_base_url, paths, state_lock

_STORE_VERSION = 1
_KEY_PREFIX = "cf_live_"
LOGIN_SOURCE_ENV = "COPPER_PILOT_LOGIN_SOURCE"
_FLOW_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{8,512}$")


class AuthenticationError(RuntimeError):
    """Authentication could not be completed."""


class LoginExpired(AuthenticationError):
    """Nobody approved the device login in time."""


@dataclass(frozen=True, slots=True)
class DeviceCredential:
    """Credential returned by CopperPilot's device login."""

    api_key: str
    fingerprint: str
    base_url: str
    issued_at: str | None = None
    expires_at: str | None = None


def _total_memory() -> int:
    if os.name == "posix":
        with contextlib.suppress(ValueError, OSError, AttributeError):
            return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    return 0


def safe_hostname() -> str:
    """Return the same URL-safe hostname shape as the desktop client."""
    value = re.sub(r"[^a-z0-9-]", "_", socket.gethostname().lower())
    value = re.sub(r"_{2,}", "_", value).strip("_")[:50]
    return value or "copper_pilot_client"


def build_fingerprint() -> str:
    """Build a stable, non-secret device fingerprint."""
    signature = "||".join(
        [
            platform.system().lower(),
            platform.machine().lower(),
            str(_total_memory()),
            platform.processor() or "unknown",
        ]
    )
    return f"{safe_hostname()}_{hashlib.sha256(signature.encode()).hexdigest()}"


def normalize_flow_token(value: object) -> str:
    """Validate a device-login flow token before it enters a URL."""
    token = str(value or "").strip()
    if token.lower() in {"", "null", "undefined"} or not _FLOW_TOKEN_RE.fullmatch(token):
        raise AuthenticationError("The device login flow token is invalid.")
    return token


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        path.chmod(stat.S_IRWXU)


def save_credential(credential: DeviceCredential, target: Path | None = None) -> tuple[str, ...]:
    """Atomically save a credential with dcode-equivalent file protections."""
    destination = target or paths().auth
    _private_dir(destination.parent)
    payload = json.dumps(
        {"version": _STORE_VERSION, "credential": asdict(credential)},
        separators=(",", ":"),
    ).encode()
    warnings: list[str] = []
    fd, temporary_name = tempfile.mkstemp(prefix="auth-", suffix=".tmp", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        if os.name != "nt":
            temporary.chmod(stat.S_IRUSR | stat.S_IWUSR)
        with state_lock(destination):
            temporary.replace(destination)
        if os.name != "nt":
            destination.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    if os.name != "nt":
        mode = stat.S_IMODE(destination.stat().st_mode)
        if mode != 0o600:
            warnings.append(f"Could not restrict {destination} to mode 0600.")
    return tuple(warnings)


def load_credential(target: Path | None = None) -> DeviceCredential | None:
    """Load and validate the stored device credential."""
    destination = target or paths().auth
    try:
        data = json.loads(destination.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthenticationError(f"Credential store is unreadable: {destination}") from exc
    if not isinstance(data, dict) or data.get("version") != _STORE_VERSION:
        raise AuthenticationError("Credential store has an unsupported format.")
    item = data.get("credential")
    if not isinstance(item, dict):
        raise AuthenticationError("Credential store has no device credential.")
    credential = DeviceCredential(
        api_key=str(item.get("api_key") or ""),
        fingerprint=str(item.get("fingerprint") or ""),
        base_url=str(item.get("base_url") or ""),
        issued_at=item.get("issued_at"),
        expires_at=item.get("expires_at"),
    )
    if not credential.api_key.startswith(_KEY_PREFIX) or not credential.fingerprint:
        raise AuthenticationError("Stored CopperPilot credential is invalid.")
    return credential


def clear_credential(target: Path | None = None) -> bool:
    """Delete the stored credential."""
    destination = target or paths().auth
    if not destination.parent.is_dir():
        return False
    with state_lock(destination):
        try:
            destination.unlink()
        except FileNotFoundError:
            return False
    return True


async def validate_credential(credential: DeviceCredential) -> bool:
    """Validate credential lifecycle status without logging secret content."""
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{credential.base_url}/api/copperpilot/analyze/token_limits",
            headers={
                "Authorization": f"Bearer {credential.api_key}",
                "X-CopperPilot-Fingerprint": credential.fingerprint,
            },
        )
    if response.status_code in {401, 403}:
        return False
    response.raise_for_status()
    with contextlib.suppress(ValueError):
        from copper_pilot_cli.copper_account import remember_account

        limits = response.json()
        if isinstance(limits, dict):
            remember_account(credential, limits)
    return True


@dataclass(slots=True)
class LoginFlow:
    """One started device login: the page the user opens and the token we poll."""

    token: str
    url: str
    fingerprint: str
    started: float
    expires_in: float

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.started >= self.expires_in


def open_url_quietly(url: str) -> bool:
    """Open ``url`` in the user's browser without touching this process's stdout.

    ``webbrowser`` lets the browser inherit stdout, which corrupts a stdio MCP
    stream; the launcher here gets ``/dev/null`` for its output instead.
    Honors ``BROWSER`` like ``webbrowser`` does. Returns False when nothing
    could be launched.
    """
    import shlex
    import subprocess
    import sys

    commands: list[list[str]] = []
    for entry in (os.environ.get("BROWSER") or "").split(os.pathsep):
        if entry.strip():
            parts = shlex.split(entry)
            commands.append(
                [part.replace("%s", url) for part in parts]
                if any("%s" in part for part in parts)
                else [*parts, url]
            )
    if sys.platform == "darwin":
        commands.append(["open", url])
    elif os.name == "nt":
        with contextlib.suppress(OSError):
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
            return True
    else:
        commands.append(["xdg-open", url])
    for command in commands:
        try:
            subprocess.Popen(  # noqa: S603 - the user's own browser launcher
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            continue
        return True
    return False


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def cli_login_source() -> str:
    """Where a login of the CLI itself was started: the sign-in page sends people back there.

    The KiCad plugin runs the CLI for its login and says so in the environment.
    """
    return "kicad_plugin" if os.environ.get(LOGIN_SOURCE_ENV) == "kicad_plugin" else "cli"


class DeviceLogin:
    """Run CopperPilot's browser-based device login flow.

    ``source`` only chooses what the sign-in page says at the end; None names nobody.
    """

    def __init__(
        self,
        base_url: str | None = None,
        client_version: str = __version__,
        *,
        source: str | None = None,
    ) -> None:
        self.base_url = (base_url or api_base_url()).rstrip("/")
        self.client_version = client_version
        self.source = source

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/api/copperpilot/auth/api-keys-device-login-flow"

    async def start(self) -> LoginFlow:
        """Create a flow; the user approves this device at ``flow.url``."""
        fingerprint = build_fingerprint()
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                self.endpoint,
                json={
                    "host_name": safe_hostname(),
                    "fingerprint": fingerprint,
                    "platform": platform.system().lower(),
                    "client_version": self.client_version,
                    **({"login_source": self.source} if self.source else {}),
                },
            )
            response.raise_for_status()
            body = response.json()
        token = normalize_flow_token(body.get("flow_token"))
        return LoginFlow(
            token=token,
            url=f"{self.base_url}/createKey?flow_token={quote(token)}",
            fingerprint=fingerprint,
            started=time.monotonic(),
            expires_in=min(
                max(int(body.get("expires_in_seconds") or body.get("expires_in") or 300), 1),
                900,
            ),
        )

    async def wait(self, flow: LoginFlow, timeout: float | None = None) -> DeviceCredential | None:  # noqa: ASYNC109
        """Poll until the user approves (saved and returned) or ``timeout`` passes (None).

        Raises ``AuthenticationError`` when the flow expired or was rejected.
        """
        deadline = time.monotonic() + (timeout if timeout is not None else flow.expires_in)
        async with httpx.AsyncClient(timeout=30) as client:
            while not flow.expired:
                elapsed = time.monotonic() - flow.started
                delay = 0.3 if elapsed < 10 else 1.0
                poll = await client.get(self.endpoint, params={"flow_token": flow.token})
                if flow.expired:
                    break  # the answer came too late; a login nobody waits for is not saved
                if poll.status_code == 200:
                    result = _json_object(poll)
                    key = str(result.get("api_key") or "")
                    if result.get("status") == "ready" and key.startswith(_KEY_PREFIX):
                        credential = DeviceCredential(
                            api_key=key,
                            fingerprint=flow.fingerprint,
                            base_url=self.base_url,
                            issued_at=result.get("issued_at"),
                            expires_at=result.get("expires_at"),
                        )
                        save_credential(credential)
                        return credential
                elif poll.status_code in {401, 410}:
                    kind = LoginExpired if poll.status_code == 410 else AuthenticationError
                    raise kind("Device login expired or was rejected.")
                elif poll.status_code == 409:
                    pending = _json_object(poll)
                    code = pending.get("error_code")
                    if code == "FLOW_EXPIRED":
                        raise LoginExpired("Device login expired.")
                    if code not in {None, "FLOW_PENDING"}:
                        # Never the server's own words: they could hold anything.
                        raise AuthenticationError(
                            "This device login was already used. Start a new one."
                            if code == "FLOW_ALREADY_CONSUMED"
                            else "Device login failed."
                        )
                    with contextlib.suppress(ValueError, TypeError, json.JSONDecodeError):
                        retry = pending.get("retry_after_ms")
                        if retry is not None:
                            delay = max(0.2, min(float(retry) / 1000, 5))
                else:
                    poll.raise_for_status()
                if time.monotonic() + delay > deadline:
                    return None
                await asyncio.sleep(delay)
        raise LoginExpired("Device login timed out.")

    async def login(self, *, open_browser: bool = True, on_url: Any = None) -> DeviceCredential:
        """Start a flow, open the browser, and poll until ready.

        ``on_url(url)`` is called with the login page (to print it for the
        user when no browser can open, e.g. over SSH).
        """
        flow = await self.start()
        if on_url is not None:
            on_url(flow.url)
        if open_browser and not open_url_quietly(flow.url):
            with contextlib.suppress(Exception):
                webbrowser.open(flow.url)
        credential = await self.wait(flow)
        if credential is None:  # pragma: no cover - wait() without timeout never returns None
            raise AuthenticationError("Device login timed out.")
        return credential
