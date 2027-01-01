"""``auth ... --json`` and ``usage``: login and plan state for other programs.

Every answer is a JSON object on one line of stdout. Nothing here prints the API
key, and error messages never contain a login URL. docs/acp.md is the contract.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import signal
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from copper_pilot_cli._version import __version__
from copper_pilot_cli.copper_account import forget_account, known_account, remember_account
from copper_pilot_cli.copper_api import format_token_limits, limits_reset_time, token_limits
from copper_pilot_cli.copper_auth import (
    AuthenticationError,
    DeviceCredential,
    DeviceLogin,
    LoginExpired,
    clear_credential,
    cli_login_source,
    load_credential,
    open_url_quietly,
)
from copper_pilot_cli.copper_config import api_base_url

CANCELLED_EXIT = 130
_LOOKUP_SECONDS = 10.0

Emit = Callable[[dict[str, Any]], None]


def emit(value: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _stored() -> DeviceCredential | None:
    try:
        return load_credential()
    except AuthenticationError:
        return None


def _rejected(exc: httpx.HTTPError) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}


def _network_message(exc: httpx.HTTPError) -> str:
    # Never ``str(exc)``: it can contain the login URL.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"CopperPilot answered with HTTP {exc.response.status_code}."
    return f"Could not reach CopperPilot ({type(exc).__name__})."


class _Malformed(ValueError):
    """An answer of 200 that is not about limits."""


async def _limits(credential: DeviceCredential) -> dict[str, Any]:
    """Raises ``ValueError`` unless the answer has what every limits answer has."""
    limits = await token_limits(credential, request_timeout=_LOOKUP_SECONDS)
    flags = (limits.get(name) for name in ("window_open", "overage_valid", "can_purchase_overage"))
    if (
        _percent(limits.get("window_usage_percentage")) is None
        or not all(isinstance(flag, bool) for flag in flags)
        or _text(limits.get("week_reset_state")) is None
    ):
        raise _Malformed
    return limits


async def _check(credential: DeviceCredential) -> tuple[bool | None, str | None]:
    """Whether the login still works (None: could not tell) and its account."""
    try:
        limits = await _limits(credential)
    except httpx.HTTPError as exc:
        return (False if _rejected(exc) else None), known_account(credential)
    except ValueError:
        # Something else answered, a proxy for example: that says nothing about the login.
        return None, known_account(credential)
    return True, remember_account(credential, limits)


# ------------------------------------------------------------------- auth login


def _watch_stdin(cancel: Callable[[], None]) -> None:
    """Call ``cancel`` when stdin closes: the program that started us went away."""

    def read() -> None:
        with contextlib.suppress(OSError, ValueError):
            while os.read(0, 4096):
                pass
        cancel()

    threading.Thread(target=read, name="stdin-watch", daemon=True).start()


async def _login(emit: Emit, *, force: bool, open_browser: bool) -> dict[str, Any]:
    """Run the login; returns the last event."""

    def approved(credential: DeviceCredential, account: str | None, already: bool) -> Any:
        return {
            "event": "approved",
            "alreadyLoggedIn": already,
            "baseUrl": credential.base_url,
            "accountId": account,
        }

    existing = _stored()
    if existing is not None and not force:
        if existing.base_url.rstrip("/") == api_base_url().rstrip("/"):
            valid, account = await _check(existing)
            if valid is not False:  # offline: keep the stored login rather than replace it
                return approved(existing, account, True)
    login = DeviceLogin(client_version=__version__, source=cli_login_source())
    flow = await login.start()
    expires = datetime.now(UTC) + timedelta(seconds=flow.expires_in)
    opened = open_browser and open_url_quietly(flow.url)
    emit(
        {
            "event": "waiting",
            "url": flow.url,
            "expiresAt": expires.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "browserOpened": opened,
        }
    )
    credential = await login.wait(flow)
    if credential is None:
        raise LoginExpired("Device login timed out.")
    try:
        _valid, account = await _check(credential)
    except asyncio.CancelledError:
        account = None  # the login itself is saved, so it is not cancelled any more
    return approved(credential, account, False)


async def login_json(
    *,
    force: bool = False,
    open_browser: bool = True,
    emit: Emit = emit,
    watch_stdin: Callable[[Callable[[], None]], None] = _watch_stdin,
) -> int:
    """``auth login --json``; cancelled by a closed stdin, SIGTERM or Ctrl+C."""
    emit({"event": "starting"})
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(_login(emit, force=force, open_browser=open_browser))

    def cancel() -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closed: already finished
            loop.call_soon_threadsafe(task.cancel)

    with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    watch_stdin(cancel)
    try:
        last = await task
    except asyncio.CancelledError:
        task.cancel()
        last = {"event": "cancelled"}
    except LoginExpired:
        last = {"event": "expired"}
    except AuthenticationError as exc:
        last = {"event": "error", "code": "rejected", "message": str(exc)}
    except httpx.HTTPError as exc:
        last = {"event": "error", "code": "network", "message": _network_message(exc)}
    except Exception as exc:  # noqa: BLE001 - the last line must always be an outcome
        last = {"event": "error", "code": "internal", "message": type(exc).__name__}
    finally:
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.remove_signal_handler(signal.SIGTERM)
    emit(last)
    return {"approved": 0, "cancelled": CANCELLED_EXIT}.get(last["event"], 1)


# --------------------------------------------------------- auth status, logout


async def status_json(validate: bool = False, *, emit: Emit = emit) -> int:
    error: str | None = None
    credential: DeviceCredential | None = None
    try:
        credential = load_credential()
    except AuthenticationError:
        error = "unreadable"
    valid: bool | None = None
    account = known_account(credential) if credential else None
    if credential is not None and validate:
        valid, account = await _check(credential)
        if valid is None:
            error = "network"
    emit(
        {
            "authenticated": credential is not None,
            "baseUrl": credential.base_url if credential else None,
            "issuedAt": credential.issued_at if credential else None,
            "expiresAt": credential.expires_at if credential else None,
            "accountId": account,
            "valid": valid,
            "error": error,
        }
    )
    return 0 if credential is not None and valid is not False else 1


def logout_json(emit: Emit = emit) -> int:
    try:
        removed = clear_credential()
    except OSError as exc:
        message = f"The login could not be deleted ({type(exc).__name__})."
        emit({"loggedOut": False, "error": {"code": "internal", "message": message}})
        return 1
    emit({"loggedOut": removed})
    forget_account()
    return 0


# ------------------------------------------------------------------------ usage


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _percent(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(min(100.0, max(0.0, number)), 2) if math.isfinite(number) else None


def usage_view(limits: dict[str, Any], account: str | None) -> dict[str, Any]:
    """The plan and limits of a ``token_limits`` answer. Percentages, no token counts."""
    reason = _text(limits.get("block_reason"))
    overage = limits.get("overage_valid") is True
    return {
        "accountId": account,
        "account": {
            "email": _text(limits.get("user_email")),
            "name": _text(limits.get("user_name")),
        },
        "plan": _text(limits.get("plan_tier")),
        "window": {
            "open": limits.get("window_open") is True,
            "usedPercent": _percent(limits.get("window_usage_percentage")),
            "endsAt": _text(limits.get("window_ends_at")),
        },
        "week": {
            "state": _text(limits.get("week_reset_state")),
            "endsAt": _text(limits.get("week_ends_at")),
        },
        "overage": {
            "active": overage,
            "usedPercent": _percent(limits.get("overage_usage_percentage")) if overage else None,
            "canPurchase": limits.get("can_purchase_overage") is True,
        },
        "blocked": {
            "reason": reason,
            "resetsAt": limits_reset_time(limits),
            "message": _text(limits.get("public_message")),
        }
        if reason
        else None,
    }


async def usage_command(*, as_json: bool, emit: Emit = emit) -> int:
    """``copper-pilot usage [--json]``."""
    code, message = "login_required", "Login required; run `copper-pilot auth login`."
    credential = _stored()
    if credential is not None:
        try:
            limits = await _limits(credential)
        except httpx.HTTPError as exc:
            if not _rejected(exc):
                code, message = "network", _network_message(exc)
        except ValueError:
            code, message = "internal", "CopperPilot sent an answer that makes no sense."
        else:
            account = remember_account(credential, limits)
            if as_json:
                emit(usage_view(limits, account))
            else:
                plan = _text(limits.get("plan_tier"))
                print(f"Plan: {plan}\n" * bool(plan) + format_token_limits(limits))
            return 0
    if as_json:
        emit({"error": {"code": code, "message": message}})
    else:
        print(f"copper-pilot: {message}", file=sys.stderr)
    return 1


__all__ = ["login_json", "logout_json", "status_json", "usage_command", "usage_view"]
