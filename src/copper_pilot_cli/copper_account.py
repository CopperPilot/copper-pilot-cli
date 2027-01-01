"""Which CopperPilot account this login belongs to, as an opaque id.

The stored credential does not name its account, so the id is learned from the
usage endpoint and remembered next to the credential. It lets chats and clients
tell accounts apart, offline too, without storing an email address.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
from typing import Any

from copper_pilot_cli.copper_auth import AuthenticationError, DeviceCredential, load_credential
from copper_pilot_cli.copper_config import atomic_write_text, paths, state_lock

# Checkpoint metadata key of the account a chat's last turn ran under.
ACCOUNT_KEY = "copper_account"


def account_id(base_url: str, email: str) -> str:
    """A stable id for one account on one server."""
    source = f"copper-pilot account\n{base_url.rstrip('/').lower()}\n{email.strip().lower()}"
    return f"acct_{hashlib.sha256(source.encode()).hexdigest()[:32]}"


def _store() -> Path:
    return paths().state / "account.json"


def _login_id(credential: DeviceCredential) -> str:
    """Ties the remembered account to one login without repeating its key."""
    return hashlib.sha256(f"copper-pilot login\n{credential.api_key}".encode()).hexdigest()


def remember_account(credential: DeviceCredential, limits: dict[str, Any]) -> str | None:
    """The account in a ``token_limits`` answer, saved for later; None if it names none."""
    email = limits.get("user_email")
    if not isinstance(email, str) or not email.strip():
        return known_account(credential)
    identifier = account_id(credential.base_url, email)
    if known_account(credential) != identifier:
        # Another process may have signed in meanwhile: only the stored login's account
        # is kept, or the older one would push out the newer one's.
        with contextlib.suppress(OSError), state_lock(paths().auth):
            if _is_stored(credential):
                atomic_write_text(
                    _store(),
                    json.dumps({"login": _login_id(credential), "account": identifier}),
                    mode=0o600,
                )
    return identifier


def _is_stored(credential: DeviceCredential) -> bool:
    try:
        stored = load_credential()
    except AuthenticationError:
        return False
    return stored is not None and stored.api_key == credential.api_key


def known_account(credential: DeviceCredential) -> str | None:
    """The remembered account of this login; None until the CLI was online with it."""
    try:
        data = json.loads(_store().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("login") != _login_id(credential):
        return None
    identifier = data.get("account")
    return identifier if isinstance(identifier, str) else None


def forget_account() -> None:
    """Drop the remembered account, unless it is that of a login made just now."""
    with contextlib.suppress(OSError), state_lock(paths().auth):
        try:
            stored = load_credential()
        except AuthenticationError:
            stored = None
        if stored is None or known_account(stored) is None:
            _store().unlink()


__all__ = ["ACCOUNT_KEY", "account_id", "forget_account", "known_account", "remember_account"]
